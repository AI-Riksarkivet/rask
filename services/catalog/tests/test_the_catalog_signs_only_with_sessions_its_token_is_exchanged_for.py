"""The catalog holds no store key. It signs its own requests, and vends, with sessions exchanged for its pod's token.

moto stands in for the store and enforces IAM policy. It checks no token, so the tests read what each exchange asked for
from moto itself. A session expires when moto forgets it, and the clocks of catalog and store are moved apart by hand.
"""

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx2
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from moto.sts import models as sts_models

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.storage import store_session
from tests import seeding
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


#: The account moto files every role and session under.
ACCOUNT = "123456789012"
ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
ROWS = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "v": ["a", "b", "c"]})
#: An hour, so that a session renewed at the half still has thirty minutes for a request holding it.
SESSION_SECONDS = 3600
#: In the estate bucket, a write policy naming such a location and one data directory is 2,048 characters, all STS takes.
LONGEST_BESIDE_A_DATA_DIRECTORY = 96


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class _Rig:
    """The running catalog, its token file, the role the token maps to, and moto's record of its sessions."""

    def __init__(self, *, catalog: TestClient, clock: _Clock, token: Path, role_arn: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.catalog = catalog
        self.clock = clock
        self.token = token
        self.role_arn = role_arn
        self.bucket = bucket
        self._monkeypatch = monkeypatch

    def sessions(self) -> list[Any]:
        """Every session moto issued for this rig's role, oldest first."""
        return [role for role in sts_models.sts_backends[ACCOUNT]["aws"].assumed_roles if role.role_arn == self.role_arn]

    def own(self) -> Any:  # noqa: ANN401 — moto's AssumedRole
        """The newest session the catalog exchanged for its own IO."""
        return [role for role in self.sessions() if role.session_name == "catalog"][-1]

    def expire(self, session: Any) -> None:  # noqa: ANN401 — moto's AssumedRole
        """Drop `session` at the store, which refuses what it signs from now on."""
        sts_models.sts_backends[ACCOUNT]["aws"].assumed_roles.remove(session)

    def later(self, seconds: float) -> None:
        """Move the catalog's clock forward, then wake its session holder once."""
        self.clock.now += seconds
        app_of(self.catalog).state.store_session.refresh_if_due()

    def with_warehouses(self) -> None:
        """Serve warehouses without vending: a new warehouse's probe needs a session policy, which moto does not enforce."""
        from catalog.api.dependencies import get_vendor
        from catalog.core.vending import ModeBVendor

        app_of(self.catalog).dependency_overrides[get_vendor] = ModeBVendor


@pytest.fixture
def store_clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the store's clock ahead of the catalog's by the seconds a case names."""
    ahead = getattr(request, "param", 0)
    if ahead:
        moto_now = sts_models.utcnow
        monkeypatch.setattr(sts_models, "utcnow", lambda: moto_now() + timedelta(seconds=ahead))


@pytest.fixture
def encryption(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the encryption at rest a vend carries, where a case names one."""
    for key, value in getattr(request, "param", {}).items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def sessions(store_clock: None, encryption: None, two_stores: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:  # noqa: ANN401 — conftest.TwoStores
    """The catalog with a projected token and no key pair anywhere."""
    from catalog.core.config import get_settings

    clock = _Clock()
    monkeypatch.setattr(store_session, "SESSIONS", store_session.SessionCache(clock=clock))
    # The estate bucket, and every bucket the catalog provisions beside it.
    role_arn = two_stores.role_on(f"{two_stores.estate_bucket}*")
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{two_stores.estate_bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{two_stores.estate_bucket}",
        "LANCE_S3_ENDPOINT": two_stores.url,
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "LANCE_S3_STS_ENDPOINT": two_stores.url,
        "LANCE_S3_ASSUME_ROLE_ARN": role_arn,
        "LANCE_S3_SESSION_SECONDS": str(SESSION_SECONDS),
        "LANCE_VENDING_MODE": "web_identity",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield _Rig(catalog=client, clock=clock, token=token, role_arn=role_arn, bucket=two_stores.estate_bucket, monkeypatch=monkeypatch)
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def _a_namespace_create(rig: _Rig) -> Callable[[], httpx2.Response]:
    return lambda: rig.catalog.post(f"/v1/namespace/lance_catalog$ses{uuid.uuid4().hex[:10]}/create", json={})


def _a_table_create(rig: _Rig) -> Callable[[], httpx2.Response]:
    namespace = f"lance_catalog$ses{uuid.uuid4().hex[:10]}"
    assert rig.catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    return lambda: rig.catalog.post(f"/v1/table/{namespace}${uuid.uuid4().hex[:10]}/create", content=encode_arrow_stream(ROWS), headers=ARROW)


def _a_bucket_it_provisions(rig: _Rig) -> Callable[[], httpx2.Response]:
    rig.with_warehouses()
    project = f"ses{uuid.uuid4().hex[:10]}"
    assert rig.catalog.post("/management/v1/projects", json={"id": project}).status_code == 200

    def create() -> httpx2.Response:
        warehouse = f"wh{uuid.uuid4().hex[:10]}"
        return rig.catalog.post("/management/v1/warehouses", json={"id": warehouse, "project": project, "bucket": f"{rig.bucket}-{warehouse}"})

    return create


@pytest.mark.parametrize(
    ("door", "store_clock"),
    [
        pytest.param(_a_namespace_create, 0, id="the-native-namespace-connection"),
        pytest.param(_a_table_create, 0, id="a-pylance-write"),
        pytest.param(_a_bucket_it_provisions, 0, id="a-bucket-it-provisions"),
        pytest.param(_a_namespace_create, 3600, id="a-store-whose-clock-is-an-hour-ahead"),
    ],
    indirect=["store_clock"],
)
def test_the_catalogs_session_is_exchanged_again_before_it_expires_without_a_restart(
    sessions: _Rig, door: Callable[[_Rig], Callable[[], httpx2.Response]]
) -> None:
    call = door(sessions)
    first = call()
    assert first.status_code == 200, f"the catalog did not sign with the session it was issued: {first.text}"
    held = sessions.own()

    sessions.later(SESSION_SECONDS / 2 + 1)
    sessions.expire(held)
    response = call()

    assert response.status_code == 200, f"the running catalog still signs with the session the store expired: {response.text}"


def test_a_vend_is_a_session_of_its_own_named_for_the_caller(sessions: _Rig) -> None:
    table = f"lance_catalog$ses{uuid.uuid4().hex[:10]}$t"
    assert sessions.catalog.post(f"/v1/namespace/{table.rpartition('$')[0]}/create", json={}).status_code == 200
    assert sessions.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(ROWS), headers=ARROW).status_code == 200
    from catalog.api.security import authenticate

    app_of(sessions.catalog).dependency_overrides[authenticate] = lambda: ServicePrincipal.for_account("system:serviceaccount:rask:rask-sa-maintenance")

    vended = sessions.catalog.post(f"/management/v1/table/{table}/credentials")

    assert vended.status_code == 200, vended.text
    body = vended.json()
    options = body["credentials"]["storage_options"]
    session = next(role for role in sessions.sessions() if role.access_key_id == options["aws_access_key_id"])
    assert session.access_key_id != sessions.own().access_key_id, "a vend handed out the catalog's own session"
    assert session.session_name == "kubernetes-system-serviceaccount-rask-rask-sa-maintenan-af1838a2"
    assert options["aws_session_token"] == session.session_token
    # moto keeps a session's expiry as a naive UTC datetime.
    assert body["credentials"]["expires_at_millis"] == int(session.expiration.replace(tzinfo=UTC).timestamp() * 1000)


KMS_KEY = "arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"


@pytest.mark.parametrize(
    "encryption",
    [{"LANCE_S3_SERVER_SIDE_ENCRYPTION": "aws:kms", "LANCE_S3_SSE_KMS_KEY_ID": KMS_KEY, "LANCE_S3_SSE_BUCKET_KEY_ENABLED": "true"}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("tier", "kms_actions"),
    [
        pytest.param("read", ["kms:Decrypt"], id="read-decrypts-only"),
        pytest.param("write", ["kms:Decrypt", "kms:GenerateDataKey"], id="write-also-encrypts"),
        pytest.param("maintain", ["kms:Decrypt"], id="maintain-decrypts-only"),
    ],
)
def test_a_vend_may_use_the_configured_kms_key_and_no_other(sessions: _Rig, tier: str, kms_actions: list[str]) -> None:
    """S3 asks `kms:Decrypt` of a GET, `kms:GenerateDataKey` of a PUT and both of a multipart upload.

    Without them every read and write of a table encrypted with the key is refused. A tier that puts nothing only decrypts.
    """
    table = f"lance_catalog$ses{uuid.uuid4().hex[:10]}$t"
    assert sessions.catalog.post(f"/v1/namespace/{table.rpartition('$')[0]}/create", json={}).status_code == 200
    assert sessions.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(ROWS), headers=ARROW).status_code == 200

    vended = sessions.catalog.post(f"/management/v1/table/{table}/credentials", params={"tier": tier})

    assert vended.status_code == 200, vended.text
    options = vended.json()["credentials"]["storage_options"]
    encryption = {key: value for key, value in options.items() if "server_side_encryption" in key or "sse" in key}
    assert encryption == {"aws_server_side_encryption": "aws:kms", "aws_sse_kms_key_id": KMS_KEY, "aws_sse_bucket_key_enabled": "true"}
    session = next(role for role in sessions.sessions() if role.access_key_id == options["aws_access_key_id"])
    assert session.policy == json.dumps(json.loads(session.policy), separators=(",", ":")), "sent padded, the policy fits less of the 2,048 STS takes"
    granted = [statement for statement in json.loads(session.policy)["Statement"] if any(action.startswith("kms:") for action in statement["Action"])]
    assert granted == [
        {"Sid": "KmsAccess", "Effect": "Allow", "Action": kms_actions, "Resource": KMS_KEY, "Condition": {"StringLike": {"kms:ViaService": "s3.*"}}}
    ]


def test_a_vend_whose_policy_sts_would_refuse_is_refused_naming_why(sessions: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """STS takes a session policy of at most 2,048 characters, which a long location, several bases or a KMS key can pass.

    The reason is in the title and the extension members, since a 5xx's detail is redacted. The limit is lowered here so
    that an ordinary table's policy is past it.
    """
    from catalog.core import vending

    table = f"lance_catalog$ses{uuid.uuid4().hex[:10]}$t"
    assert sessions.catalog.post(f"/v1/namespace/{table.rpartition('$')[0]}/create", json={}).status_code == 200
    assert sessions.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(ROWS), headers=ARROW).status_code == 200
    exchanged = len(sessions.sessions())
    monkeypatch.setattr(vending, "SESSION_POLICY_LIMIT", 100)

    refused = sessions.catalog.post(f"/management/v1/table/{table}/credentials", params={"tier": "write"})

    body = refused.json()
    assert (refused.status_code, refused.headers["content-type"], body["code"], body["title"]) == (
        500,
        "application/problem+json",
        18,
        "SessionPolicyTooLongError",
    )
    assert body["session_policy_limit"] == 100 < body["session_policy_characters"]
    assert len(sessions.sessions()) == exchanged, "the store was asked to take a policy the catalog knew it refuses"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        pytest.param(403, b"<ErrorResponse><Error><Code>AccessDenied</Code></Error></ErrorResponse>", id="the-store-refuses-the-token"),
        pytest.param(403, b"RBAC: access denied", id="a-gateway-answers-for-the-store"),
    ],
)
def test_a_vend_whose_exchange_issues_no_session_answers_unavailable(sessions: _Rig, status: int, body: bytes) -> None:
    """The token is the catalog's own. A 401 would send the caller to sign in again, which cannot help."""
    from catalog.api.dependencies import get_vendor
    from catalog.core.vending import WebIdentityVendor

    class _Sts(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the name the base class gives it
            """Quiet."""

    table = f"lance_catalog$ses{uuid.uuid4().hex[:10]}$t"
    assert sessions.catalog.post(f"/v1/namespace/{table.rpartition('$')[0]}/create", json={}).status_code == 200
    assert sessions.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(ROWS), headers=ARROW).status_code == 200
    with ThreadingHTTPServer(("127.0.0.1", 0), _Sts) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        identity = store_session.WebIdentity(
            token_file=sessions.token, endpoint=f"http://127.0.0.1:{server.server_address[1]}", region="us-east-1", role_arn=sessions.role_arn
        )
        app_of(sessions.catalog).dependency_overrides[get_vendor] = lambda: WebIdentityVendor(identity=identity)
        try:
            response = sessions.catalog.post(f"/management/v1/table/{table}/credentials")
        finally:
            server.shutdown()

    assert (response.status_code, response.headers["content-type"], response.json()["code"]) == (503, "application/problem+json", 17), response.text


def test_a_location_is_registered_only_where_a_write_credential_can_name_it(
    two_store_catalog: TestClient,
    two_stores: Any,  # noqa: ANN401 — conftest.TwoStores
    catalog_database: PostgresDatabase,
) -> None:
    """The table's data directory is in the policy too, so it takes from the room the location has."""

    def register(name: str, location: str) -> httpx2.Response:
        lance.write_dataset(
            ROWS,
            f"s3://{two_stores.estate_bucket}/{location}",
            storage_options={"endpoint": two_stores.url, "allow_http": "true", "region": "us-east-1", **two_stores.estate.model_dump()},
            data_storage_version="2.2",
            enable_stable_row_ids=True,
            initial_bases=[lance.DatasetBasePath(f"{two_stores.plain_base}/{uuid.uuid4().hex}", is_dataset_root=False, name="data")],
        )
        return two_store_catalog.post(f"/v1/table/lance_catalog$mb${name}/register", json={"location": location})

    longest, past = "r" * LONGEST_BESIDE_A_DATA_DIRECTORY, "p" * (LONGEST_BESIDE_A_DATA_DIRECTORY + 1)
    fits = register("fits", longest)
    assert fits.status_code == 200, fits.text
    vended = two_store_catalog.post("/management/v1/table/lance_catalog$mb$fits/credentials", params={"tier": "write"})
    assert (vended.status_code, vended.json().get("mode")) == (200, "direct"), vended.text

    refused = register("past", past)

    assert (refused.status_code, refused.json().get("code")) == (400, 13), refused.text
    assert refused.json()["detail"] == (
        f"register location {past!r} is too long for a write credential to name: at most {LONGEST_BESIDE_A_DATA_DIRECTORY} characters fit here "
        "beside the 1 data directory the dataset declares, and a character outside ASCII takes the room of six or more. Move the dataset to a "
        "shorter path beneath the namespace root, then register that"
    )
    assert seeding.table_at(catalog_database.url, f"s3://{two_stores.estate_bucket}/{past}") is None, "a refused registration left a row"


def test_a_session_the_catalog_cannot_renew_is_refused_once_it_expires(sessions: _Rig) -> None:
    """The projected token is gone, so nothing can be exchanged.

    A catalog that kept the token it read at boot would go on signing for an identity the kubelet has withdrawn.
    """
    call = _a_namespace_create(sessions)
    assert call().status_code == 200
    sessions.token.unlink()

    sessions.later(SESSION_SECONDS)
    response = call()

    assert (response.status_code, response.headers["content-type"]) == (503, "application/problem+json"), response.text
    assert response.json()["code"] == 17, response.text
