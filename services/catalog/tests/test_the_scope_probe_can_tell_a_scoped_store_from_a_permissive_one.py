"""The warehouse storage probe tells a store that enforces a credential's scope from one that accepts it and ignores it.

Both kinds of store are faked. A fake refusal is a `ClientError` with the store's status and code, and a request the
store never answered is a transport error, which the probe must not read as a refusal.
"""

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import EndpointConnectionError
from pydantic import SecretStr

from catalog.api.authz.context import AuthzContext
from catalog.api.v1.endpoints import warehouses as endpoint
from catalog.core.vending import ReclaimScope, VendedSession
from catalog.services import storage_probe
from catalog.services.vend_probe import CAS_CHECK, SCOPE_CHECK, STORE_ANSWERED, ProbeCheck
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase
from tests.store_answers import answered


if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = "s3://tenant-bucket/acme/warehouse"
#: The warehouse the door probes, and its bucket.
WAREHOUSE, WAREHOUSE_BUCKET = "acme-wh", "tenant-bucket"


class _Vendor:
    """A `CredentialVendor` that records the location it was asked to scope to."""

    def __init__(self, *, credentials: VendedSession | None, error: Exception | None = None) -> None:
        self._credentials = credentials
        self._error = error
        self.asked: list[tuple[str, str]] = []

    def vend(
        self,
        *,
        table_location: str,
        tier: str,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        self.asked.append((table_location, tier))
        if self._error is not None:
            raise self._error
        # The key names the tier, so the store below can tell the two credentials apart.
        return (
            None
            if self._credentials is None
            else self._credentials.model_copy(
                update={"key_pair": S3KeyPair(access_key_id=tier, secret_access_key=SecretStr("s"), session_token=SecretStr("t"))}
            )
        )

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
        raise AssertionError("the scope probe vends no reclaim")

    def policy_characters(self, *, table_location: str, tier: str, bases: Sequence[str] = (), data_directories: Sequence[str] = ()) -> int | None:
        raise AssertionError("the scope probe registers no table")

    def store_options(self) -> StorageOptions | None:
        raise AssertionError("the scope probe answers no client")


class _Store:
    """An object store that either honours the credential's prefix or ignores it.

    `scoped_to=None` accepts every key, as a store that ignores the session policy does. `conditional` says what a put with
    `If-None-Match` does on a key that exists: `honours` refuses it, `ignores` overwrites the key, `rejects` raises on the
    header itself. `unanswered` names a key whose put gets no answer.
    """

    def __init__(self, *, scoped_to: str | None, conditional: str = "honours", unanswered: str | None = None) -> None:
        self._scoped_to = scoped_to
        self._conditional = conditional
        self._unanswered = unanswered
        #: The tier of the credential the next request is signed with.
        self._tier = "probe"
        self.keys: dict[str, bytes] = {}
        #: Every key a put was tried at. `keys` cannot say, since the probe deletes what it wrote.
        self.attempted: list[str] = []

    def signed_as(self, tier: str) -> _Store:
        """This same store, with its next request signed by the `tier` credential."""
        self._tier = tier
        return self

    def _check(self, key: str) -> None:
        if self._scoped_to is not None and not key.startswith(self._scoped_to):
            raise answered(403, "AccessDenied")

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, IfNoneMatch: str | None = None) -> dict[str, Any]:  # noqa: N803 — boto3's own casing
        self.attempted.append(Key)
        if self._unanswered is not None and Key.endswith(self._unanswered):
            raise EndpointConnectionError(endpoint_url="http://store:9000")
        self._check(Key)
        # The write tier's policy allows no final manifest and nothing under `_refs/`.
        if self._scoped_to is not None and self._tier == "write" and (Key.endswith(".manifest") or "/_refs/" in Key):
            raise answered(403, "AccessDenied")
        if IfNoneMatch is not None:
            if self._conditional == "rejects":
                raise answered(501, "NotImplemented")
            if self._conditional == "honours" and Key in self.keys:
                raise answered(412, "PreconditionFailed")
        self.keys[Key] = Body
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self._check(Key)
        if Key not in self.keys:
            raise answered(404, "NoSuchKey")
        return {"Body": self.keys[Key]}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self._check(Key)
        self.keys.pop(Key, None)
        return {}


def _creds() -> VendedSession:
    return VendedSession(
        key_pair=S3KeyPair(access_key_id="k", secret_access_key=SecretStr("s"), session_token=SecretStr("t")),
        endpoint="http://store:9000",
        region="us-east-1",
        expires_at_millis=1,
    )


class _Installed:
    """The store the probe will build, and the prefix a scoped one refuses to write outside of.

    `run_scope_probe` builds its own client, so a test sets the prefix before the run and reads the store after it.
    """

    def __init__(self) -> None:
        self.prefix = ""
        self.store: _Store | None = None


@pytest.fixture
def store_factory(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Installed]:
    """Install a store in place of the real S3 client."""

    def _install(*, scoped: bool, conditional: str = "honours", unanswered: str | None = None) -> _Installed:
        installed = _Installed()

        def _client(endpoint_url: str | None = None, *, key_pair: S3KeyPair, **_kwargs: object) -> _Store:
            if installed.store is None:
                installed.store = _Store(scoped_to=installed.prefix if scoped else None, conditional=conditional, unanswered=unanswered)
            return installed.store.signed_as(key_pair.access_key_id)

        monkeypatch.setattr(storage_probe, "s3_client", _client)
        return installed

    return _install


def _run(vendor: _Vendor) -> list[ProbeCheck]:
    return storage_probe.run_scope_probe(ROOT, vendor=vendor, store_endpoint="http://store:9000", session_name="admin")


def _named(checks: list[ProbeCheck]) -> dict[str, str]:
    return {c.name: c.outcome for c in checks}


class TestTheProbeTellsTheTwoStoresApart:
    def test_a_store_that_honours_the_policy_reports_the_refusal_as_a_pass(self, store_factory: Callable[..., _Installed]) -> None:
        vendor = _Vendor(credentials=_creds())
        installed = store_factory(scoped=True)
        installed.prefix = "acme/warehouse/_validate/"

        checks = _run(vendor)
        outcomes = _named(checks)

        assert outcomes["issue"] == "pass"
        assert outcomes["write_inside"] == "pass"
        assert outcomes["read_inside"] == "pass"
        assert outcomes[SCOPE_CHECK] == "pass", "a refused write outside the prefix IS the control passing"
        assert outcomes["cleanup"] == "pass"
        report = endpoint.summarize_probe(checks)
        assert (report.outcome, report.enforced, report.versions_guarded) == ("pass", True, True)
        assert installed.store is not None and installed.store.keys == {}, "the probe left objects behind"

    def test_a_store_that_ignores_the_policy_is_the_finding(self, store_factory: Callable[..., _Installed]) -> None:
        """Every write the probe expects to land does land here, although a vended credential reaches the whole bucket."""
        vendor = _Vendor(credentials=_creds())
        installed = store_factory(scoped=False)
        installed.prefix = "acme/warehouse/_validate/"

        checks = _run(vendor)
        outcomes = _named(checks)
        report = endpoint.summarize_probe(checks)

        assert outcomes["write_inside"] == "pass"
        assert outcomes["read_inside"] == "pass"
        assert outcomes[SCOPE_CHECK] == "fail"
        assert report.enforced is False
        assert report.outcome == "fail", "a store that ignores the policy must not pass its own validation"
        detail = next(c.detail for c in checks if c.name == SCOPE_CHECK)
        assert "OUTSIDE" in detail, "the report must say what the store did, not merely that a step failed"


class TestAnUnexercisedControlIsUNKNOWNNotHealthy:
    def test_a_warehouse_that_vends_nothing_reports_enforced_None(self, store_factory: Callable[..., _Installed]) -> None:
        """The catalog issued no credential, so nothing was learned about its scope."""
        vendor = _Vendor(credentials=None)
        store_factory(scoped=True)

        checks = storage_probe.run_scope_probe(ROOT, vendor=vendor, store_endpoint="http://store:9000", session_name="admin")

        outcomes = _named(checks)
        assert outcomes["issue"] == "skip"
        assert [outcomes[n] for n in ("write_inside", "read_inside", SCOPE_CHECK, "cleanup")] == ["skip"] * 4
        assert endpoint.summarize_probe(checks).enforced is None

    def test_a_vendor_that_raises_is_one_reported_outcome_not_a_500(self, store_factory: Callable[..., _Installed]) -> None:
        vendor = _Vendor(credentials=None, error=RuntimeError("STS unreachable"))
        store_factory(scoped=True)

        checks = storage_probe.run_scope_probe(ROOT, vendor=vendor, store_endpoint="http://store:9000", session_name="admin")

        assert _named(checks)["issue"] == "fail"
        assert "STS unreachable" in next(c.detail for c in checks if c.name == "issue")
        assert endpoint.summarize_probe(checks).enforced is None

    def test_a_store_that_refuses_the_first_write_learns_nothing_about_scope(self, store_factory: Callable[..., _Installed]) -> None:
        """The probe could not write inside its own prefix, so a write outside it says nothing about the scope."""
        vendor = _Vendor(credentials=_creds())
        installed = store_factory(scoped=True)
        installed.prefix = "somewhere/else/"  # nothing the probe writes will be accepted

        checks = _run(vendor)
        outcomes = _named(checks)

        assert outcomes["write_inside"] == "fail"
        assert [outcomes[n] for n in ("read_inside", SCOPE_CHECK, "cleanup")] == ["skip"] * 3
        assert endpoint.summarize_probe(checks).enforced is None

    def test_a_write_outside_the_store_never_answered_learns_nothing_about_scope(self, store_factory: Callable[..., _Installed]) -> None:
        """Read as a refusal, an outage at that moment would report a guarantee nothing tested.

        The cleanup skips the key too, since a scoped credential may not delete it and nothing says it landed.
        """
        vendor = _Vendor(credentials=_creds())
        installed = store_factory(scoped=True, unanswered="_validate_scope_probe_should_fail")
        installed.prefix = "acme/warehouse/_validate/"

        checks = _run(vendor)
        outcomes = _named(checks)
        report = endpoint.summarize_probe(checks)

        assert (outcomes[SCOPE_CHECK], outcomes[STORE_ANSWERED], outcomes["cleanup"]) == ("skip", "fail", "pass")
        assert next(c.detail for c in checks if c.name == STORE_ANSWERED).startswith(f"the probe's {SCOPE_CHECK}: the store did not answer")
        assert (report.enforced, report.outcome) == (None, "fail")


class TestConditionalPut:
    """Lance commits by a put that must fail when the manifest already exists.

    On a store that ignores that condition two writers both succeed on one version, and one commit is lost with no error.
    """

    def test_a_store_that_ignores_the_header_is_reported_unsafe(self, store_factory: Callable[..., _Installed]) -> None:
        """This store answers both conditional puts with success."""
        store_factory(scoped=False, conditional="ignores")
        report = endpoint.summarize_probe(_run(_Vendor(credentials=_creds())))

        named = {c.name: c for c in report.checks}
        assert named[CAS_CHECK].outcome == "fail", named[CAS_CHECK]
        assert report.commit_safe is False, report
        assert report.outcome == "fail", "a store that cannot hold a Lance commit must not pass its own validation"

    def test_a_store_that_rejects_the_header_is_unknown_not_unsafe(self, store_factory: Callable[..., _Installed]) -> None:
        """A store that rejects the header says nothing about what a second writer would see."""
        store_factory(scoped=False, conditional="rejects")
        report = endpoint.summarize_probe(_run(_Vendor(credentials=_creds())))

        named = {c.name: c for c in report.checks}
        assert named[CAS_CHECK].outcome == "skip", named[CAS_CHECK]
        assert report.commit_safe is None, report


class TestTheProbeAsksForTheCredentialItThenTests:
    def test_each_run_uses_a_fresh_prefix(self, store_factory: Callable[..., _Installed]) -> None:
        """Two probes at once must not collide, nor one meet what a crashed run left behind."""
        first = _Vendor(credentials=_creds())
        second = _Vendor(credentials=_creds())
        installed = store_factory(scoped=False)
        installed.prefix = "acme/warehouse/_validate/"

        _run(first)
        _run(second)

        assert first.asked[0][0] != second.asked[0][0]


class TestTheDoorGatesBeforeItWrites:
    """The probe writes to a tenant's bucket, so its door asks for the right to create a warehouse.

    A refused caller gets the answer a missing warehouse gets, or the door would tell which warehouse ids exist.
    """

    @staticmethod
    def _settings() -> Any:
        return catalog_settings()

    @pytest.mark.parametrize(
        ("held", "admitted"),
        [
            pytest.param(None, False, id="a-caller-holding-nothing"),
            pytest.param("member", False, id="a-member-of-the-warehouses-project"),
            pytest.param("admin", True, id="the-projects-admin"),
        ],
    )
    def test_a_denied_caller_gets_the_same_answer_as_a_missing_warehouse(  # noqa: PLR0913 — the fixtures and the case
        self,
        catalog_database: PostgresDatabase,
        monkeypatch: pytest.MonkeyPatch,
        openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
        held: str | None,
        admitted: bool,
    ) -> None:
        """The door asks for `can_create_warehouse` on the project, which its admin holds and a member does not."""
        from catalog.core.not_found import WarehouseNotFoundError
        from lakehouse.governed import fga_provision

        if held is not None:
            openfga_store.write(("user:dex~user-1", held, "project:acme"))
        settings = governed_settings(oidc_issuer="https://dex.test/dex", oidc_audience="lance-catalog")
        probed: list[str] = []
        monkeypatch.setattr(storage_probe, "run_scope_probe", lambda *a, **k: probed.append("ran") or [])

        def _validate() -> str:
            async def _asked() -> str:
                async with (
                    fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as client,
                    opened_catalog_database() as database,
                ):
                    try:
                        await endpoint.validate_warehouse_credentials(
                            context=AuthzContext(client=client, settings=settings, token=person("user-1")),
                            database=database,
                            warehouse_id=WAREHOUSE,
                            vendor=_Vendor(credentials=None),
                        )
                    except WarehouseNotFoundError as refused:
                        return str(refused)
                    return "probed"

            return asyncio.run(_asked())

        missing = _validate()
        seeding.put_warehouse(catalog_database.url, {"id": WAREHOUSE, "bucket": WAREHOUSE_BUCKET, "project": "acme"})
        answered = _validate()

        if admitted:
            assert (answered, probed) == ("probed", ["ran"])
        else:
            assert answered == missing, "a denial must not be distinguishable from a missing warehouse"
            assert not probed, "the probe wrote to a tenant bucket before the gate answered"

    @pytest.mark.anyio
    async def test_a_permitted_caller_probes_the_warehouses_own_root(self, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
        """The root comes from the warehouse's row. Taken from the request, it could name any bucket the catalog reaches."""
        seeding.put_warehouse(catalog_database.url, {"id": WAREHOUSE, "bucket": WAREHOUSE_BUCKET, "project": "acme"})

        seen: list[str] = []

        def _probe(root_uri: str, *a: Any, **k: Any) -> list[Any]:
            seen.append(root_uri)
            return []

        monkeypatch.setattr(storage_probe, "run_scope_probe", _probe)

        async with opened_catalog_database() as database:
            report = await endpoint.validate_warehouse_credentials(
                context=AuthzContext(client=None, settings=self._settings(), token=person("user-1")),
                database=database,
                warehouse_id=WAREHOUSE,
                vendor=_Vendor(credentials=None),
            )

        assert seen == [f"s3://{WAREHOUSE_BUCKET}"]
        assert report.enforced is None, "a probe that ran no checks proved nothing, and must not read as healthy"
