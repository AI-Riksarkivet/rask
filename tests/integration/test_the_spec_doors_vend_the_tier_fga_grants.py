"""Describing or declaring a table answers a store credential for as much as the caller may do: write, read or nothing.

A stock client opens the table with it, and would use whatever is in its environment if it got none. An answer without a
credential still names the store, or the client would ask AWS for the bucket. While the catalog is read-only no write
credential is given, because the store would accept writes the catalog refuses.
"""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import EndpointConnectionError
from fastapi import Request
from fastapi.testclient import TestClient
from lance_namespace import DeclareTableResponse, DescribeNamespaceResponse
from openfga_sdk.client import OpenFgaClient
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientCheckRequest
from pydantic import SecretStr

from catalog.api.dependencies import get_resolver, get_vendor, request_settings
from catalog.core.config import get_settings
from catalog.core.vending import VendedSession, WebIdentityVendor
from catalog.services import table_claims
from lakehouse.governed import fga_reads, fga_writes
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.store_session import WebIdentity
from tests.app_state import app_of
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.governed_catalog import GovernedCatalog
from tests.unit.named_resolver import NamedResolver, uuid_of


@pytest.fixture
def vendor(client: TestClient, fake_ns: MagicMock, claim_described: Callable[[str], str]) -> Iterator[MagicMock]:
    """Alice signs in, any name resolves to the table `fake_ns` describes, and the vendor records what it is asked for."""
    app_of(client).dependency_overrides[request_settings] = lambda: governed_settings()
    claim_described("lance_catalog$db$t")
    held = table_claims.resolve(fake_ns, app_of(client).state.database, ["lance_catalog", "db", "t"])

    def _resolver(request: Request) -> NamedResolver:
        return NamedResolver(tables=lambda segments: held.model_copy(update={"segments": segments}), request=request)

    app_of(client).dependency_overrides[get_resolver] = _resolver
    verifier = MagicMock()
    verifier.verify.return_value = person()
    app_of(client).state.oidc = verifier
    fga_client = MagicMock()
    fga_client.close = AsyncMock()
    app_of(client).state.fga = fga_client
    # A declare reads the table's namespace again after writing its row, so both must name the same one.
    fake_ns.describe_namespace.return_value = DescribeNamespaceResponse(
        properties={"rask.requires_run": "true", UUID_PROPERTY: uuid_of("namespace", ["lance_catalog", "db"])}
    )
    recorder = _recording_vendor()
    app_of(client).dependency_overrides[get_vendor] = lambda: recorder
    yield recorder
    app_of(client).dependency_overrides.pop(get_vendor, None)


def _grants(monkeypatch: pytest.MonkeyPatch, relations: set[str]) -> None:
    """OpenFGA allows `relations`, and creating a table in the namespace, and nothing else."""

    async def check(_client: object, *, relation: str, **_kw: object) -> bool:
        return relation in relations or relation == "can_create_table"

    monkeypatch.setattr(fga_reads, "check", check)
    monkeypatch.setattr(fga_writes, "grant_on_create", AsyncMock())
    monkeypatch.setattr(fga_writes, "grant_before_arrival", AsyncMock())
    monkeypatch.setattr(fga_writes, "name_child", AsyncMock())
    monkeypatch.setattr(fga_writes, "revoke_object_tuples", AsyncMock(return_value=[]))


_READER = {"can_get_metadata", "can_read_data"}
_WRITER = _READER | {"can_write_data"}
_HEADERS = {"Authorization": "Bearer t"}


#: An answer that holds no key. The store's address is the clients' and not the catalog's own.
_STORE = {
    "aws_region": "eu-north-1",
    "allow_http": "false",
    "aws_virtual_hosted_style_request": "false",
    "aws_endpoint": "https://store.example.com",
    "aws_endpoint_url_s3": "https://store.example.com",
    "aws_s3_express": "false",
}


def _recording_vendor() -> MagicMock:
    """The catalog's vendor, whose credentials are not asked of a store and name the tier they were asked for."""
    identity = WebIdentity(token_file=Path("projected-token"), endpoint="http://store.internal:9000", region="eu-north-1", role_arn="arn:aws:iam::0:role/r")
    recorder = MagicMock(wraps=WebIdentityVendor(identity=identity, store_endpoint="https://store.example.com"))
    recorder.vend.side_effect = lambda **kw: VendedSession(
        key_pair=S3KeyPair(access_key_id=f"AK-{kw['tier']}", secret_access_key=SecretStr("SK")), endpoint=None, region="us-east-1", expires_at_millis=1
    )
    return recorder


@pytest.fixture
def estate(governed_catalog: GovernedCatalog) -> Iterator[tuple[GovernedCatalog, MagicMock]]:
    """The catalog with Bob's table `lance_catalog$db$t`, and the vendor, which records what it is asked for."""
    assert governed_catalog.create_in_the_estate("bob", "db").status_code == 200
    governed_catalog.create_table("bob", "lance_catalog$db$t")
    recorder = _recording_vendor()
    app_of(governed_catalog.client).dependency_overrides[get_vendor] = lambda: recorder
    yield governed_catalog, recorder
    app_of(governed_catalog.client).dependency_overrides.pop(get_vendor, None)


@pytest.fixture
def asked_of_tables(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The relations asked on a table by each call to OpenFGA, one after the other."""
    calls: list[list[str]] = []
    check, batch_check = OpenFgaClient.check, OpenFgaClient.batch_check

    async def counted_check(client: OpenFgaClient, body: ClientCheckRequest, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's own answer
        calls.extend([[body.relation]] if body.object.startswith("table:") else [])
        return await check(client, body, **kwargs)

    async def counted_batch_check(client: OpenFgaClient, body: ClientBatchCheckRequest, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's own answer
        calls.extend([relations] if (relations := [item.relation for item in body.checks if item.object.startswith("table:")]) else [])
        return await batch_check(client, body, **kwargs)

    monkeypatch.setattr(OpenFgaClient, "check", counted_check)
    monkeypatch.setattr(OpenFgaClient, "batch_check", counted_batch_check)
    return calls


_SEES, _WRITES, _READS, _MAINTAINS = "can_get_metadata", "can_write_data", "can_read_data", "can_maintain"
#: What a describe that offers a credential asks: first both of these, and then, for a caller who may not write, both of those.
_ONCE, _TWICE = [[_SEES, _WRITES]], [[_SEES, _WRITES], [_READS, _MAINTAINS]]
#: A refused caller is asked once more whether it sees the table, which chooses between a 403 and a 404.
_REFUSED = [[_SEES, _WRITES], [_SEES]]
_ASK, _DECLINE = {"vend_credentials": True}, {"vend_credentials": False}


@pytest.mark.parametrize(
    ("door", "rungs", "body", "tier", "denied", "read_only", "asked", "allowed"),
    [
        pytest.param("describe", ("reader",), {}, "read", None, False, _TWICE, [_SEES, _READS], id="a-reader-gets-the-read-tier"),
        pytest.param("describe", ("writer",), {}, "write", None, False, _ONCE, [_SEES, _WRITES], id="a-writer-gets-the-write-tier"),
        pytest.param(
            "describe",
            ("reader", "maintainer"),
            {},
            "write",
            None,
            False,
            _TWICE,
            [_SEES, _READS, _MAINTAINS],
            id="a-reader-who-maintains-gets-the-write-tier",
        ),
        pytest.param("describe", ("maintainer",), {}, None, _SEES, False, _REFUSED, [], id="a-maintainer-who-may-not-read-is-refused"),
        pytest.param("describe", ("writer",), _ASK, "write", None, False, _ONCE, [_SEES, _WRITES], id="an-explicit-ask-gets-the-same-tier"),
        pytest.param("describe", ("writer",), _DECLINE, None, None, False, [[_SEES]], [_SEES], id="asking-for-none-gets-none"),
        pytest.param("describe", (), _ASK, None, _SEES, False, _REFUSED, [], id="no-rung-that-asks-is-refused"),
        pytest.param("describe", ("describer",), _ASK, None, _READS, False, _TWICE, [_SEES], id="one-who-may-not-read-is-refused-its-ask"),
        pytest.param("describe", ("describer",), {}, None, None, False, _TWICE, [_SEES], id="one-who-sees-and-asks-for-none-is-refused-nothing"),
        pytest.param("declare", ("writer",), {}, "write", None, False, [[_WRITES]], ["can_create_table", _WRITES], id="a-declarer-gets-the-write-tier"),
        pytest.param("declare", ("writer",), _DECLINE, None, None, False, [], ["can_create_table"], id="a-declarer-asking-for-none-gets-none"),
        pytest.param("describe", ("writer",), _ASK, "read", None, True, _ONCE, [_SEES, _WRITES], id="a-writer-in-a-read-only-window-gets-the-read-tier"),
    ],
)
def test_a_spec_door_vends_the_highest_tier_fga_grants(  # noqa: PLR0913 - parametrized
    estate: tuple[GovernedCatalog, MagicMock],
    asked_of_tables: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    door: str,
    rungs: tuple[str, ...],
    body: dict[str, bool],
    tier: str | None,
    denied: str | None,
    read_only: bool,
    asked: list[list[str]],
    allowed: list[str],
) -> None:
    """`denied` is the relation a refused caller lacks, and the one denial the trail then holds. `asked` is the relations each
    OpenFGA call asks on the table, in order. `allowed` is each right that decided something, and none that was asked beside
    it."""
    catalog, vendor = estate
    if read_only:
        monkeypatch.setenv("LANCE_MAINTENANCE_READ_ONLY", "true")
        get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "vending_mode", "web_identity")
    # For a declare the rights on the namespace count, and for a describe those on the table.
    name, kind = ("lance_catalog$db$fresh", "namespace") if door == "declare" else ("lance_catalog$db$t", "table")
    obj = f"{kind}:{catalog.uuid(kind, 'lance_catalog$db' if kind == 'namespace' else name, 'bob')}"
    if rungs:
        catalog.store.write(*((catalog.person("alice"), rung, obj) for rung in rungs))
    vendor.vend.reset_mock()
    caplog.clear()
    asked_of_tables.clear()

    with caplog.at_level(logging.INFO, logger="lance.audit"):
        response = catalog.client.post(f"/v1/table/{name}/{door}", json=body, headers=catalog.bearer("alice"))

    assert asked_of_tables == asked
    allows = [r for r in caplog.records if (getattr(r, "audit.action", None), getattr(r, "audit.outcome", None)) == ("authz", "allow")]
    assert [getattr(r, "audit.relation") for r in allows] == allowed
    denials = [r for r in caplog.records if (getattr(r, "audit.action", None), getattr(r, "audit.outcome", None)) == ("authz", "deny")]
    assert [(getattr(r, "audit.relation"), getattr(r, "audit.resource"), getattr(r, "audit.table")) for r in denials] == (
        [] if denied is None else [(denied, obj, name)]
    )
    if denied is not None:
        assert (response.status_code, response.json()["code"]) == (403, 15), response.text
        assert not vendor.vend.called
        return
    assert response.status_code == 200, response.text
    if tier is None:
        assert response.json().get("storage_options") == _STORE
        assert not vendor.vend.called
        return
    assert vendor.vend.call_args.kwargs["tier"] == tier
    options = response.json()["storage_options"]
    assert options["aws_access_key_id"] == f"AK-{tier}"
    assert options["expires_at_millis"] == "1", "the spec carries a temporary credential's expiry inside storage_options"
    issued = [r for r in caplog.records if getattr(r, "audit.action", None) == "vend_credentials"]
    assert [(getattr(r, "audit.tier"), getattr(r, "audit.door")) for r in issued] == [(tier, door)], "every mint writes the issuance record"


@pytest.mark.parametrize(
    ("door", "body", "status"),
    [
        pytest.param("describe", {}, 200, id="an-offer-that-fails-leaves-the-answer-without-a-key"),
        pytest.param("describe", {"vend_credentials": True}, 503, id="an-ask-that-fails-is-the-answer"),
        pytest.param("declare", {"vend_credentials": True}, 503, id="a-declare-whose-ask-fails-takes-the-declaration-back"),
    ],
)
def test_a_vend_that_fails_fails_only_a_caller_that_asked(
    client: TestClient, fake_ns: MagicMock, vendor: MagicMock, monkeypatch: pytest.MonkeyPatch, door: str, body: dict[str, bool], status: int
) -> None:
    """A caller who only wants the metadata still gets it, with the store's address. A declare that fails this way leaves no table behind."""
    _grants(monkeypatch, _WRITER)
    fake_ns.declare_table.return_value = DeclareTableResponse(location=fake_ns.describe_table.return_value.location)
    vendor.vend.side_effect = EndpointConnectionError(endpoint_url="http://sts.unreachable")

    response = client.post(f"/v1/table/lance_catalog$db$t/{door}", json=body, headers=_HEADERS)

    assert response.status_code == status, response.text
    if status == 200:
        assert response.json().get("storage_options") == _STORE
    if door == "declare":
        assert fake_ns.drop_table.called, "the declared table is dropped so a retry can declare it again"
