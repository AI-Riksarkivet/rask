"""One corpus of requests, and the audit trail it must leave for a query to answer who did what to which table."""

import json
import logging
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from lance import blob_array, blob_field
from pydantic import BaseModel, SecretStr

from catalog.api.dependencies import get_vendor
from catalog.core.vending import Tier, VendedSession
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from tests.traces import trace_named, traceparent_named


#: The record's schema as a store or a reader takes it.
_PUBLISHED = Path(__file__).resolve().parents[3] / "docs" / "audit-records.schema.json"

_PAYLOAD = b"hello-world"
_ROWS = encode_arrow_stream(
    pa.table(
        {"id": pa.array([1, 2], pa.int64()), "payload": blob_array([_PAYLOAD, b"x"])},
        schema=pa.schema([pa.field("id", pa.int64()), blob_field("payload")]),
    )
)
_QUERY = {"k": 10, "vector": {"single_vector": []}, "columns": {"column_names": ["id"]}}
_NAME = "lance_catalog$db$t"
_TABLE = f"/v1/table/{_NAME}"
_MANAGED = f"/management/v1/table/{_NAME}"
_NAMESPACE = "lance_catalog$db"
_ABSENT = "lance_catalog$db$absent"
_ROLE = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07"
#: What a path of the corpus names, and the parameter its route template names it by; the longest name first.
_PARAMETERS = {_ABSENT: "{id}", _NAME: "{id}", _NAMESPACE: "{id}", "acme": "{project_id}", _ROLE: "{role_id}"}


class _Expected(BaseModel):
    """A record a door's trail must hold: its action and the fields it must carry."""

    action: AuditAction
    fields: dict[str, str | int | bool]


class _Door(BaseModel):
    """One request of the corpus, the status it answers and what its trail must hold."""

    request_id: str
    caller: str
    method: str
    path: str
    keywords: dict[str, Any]
    status: int
    expected: list[_Expected]


#: The corpus, in the order it is sent. The change feed is asked with no version, so its record names the one it resolved.
_CORPUS = [
    _Door(
        request_id="create",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/create",
        keywords={"content": _ROWS, "headers": {"Content-Type": ARROW_STREAM_MEDIA_TYPE}},
        status=200,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "allow"})],
    ),
    _Door(
        request_id="describe",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/describe",
        keywords={"json": {}},
        status=200,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "allow", "audit.table": _NAME})],
    ),
    _Door(
        request_id="describe-namespace",
        caller="alice",
        method="POST",
        path=f"/v1/namespace/{_NAMESPACE}/describe",
        keywords={"json": {}},
        status=200,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "allow", "audit.namespace": _NAMESPACE})],
    ),
    _Door(
        request_id="access-check",
        caller="alice",
        method="POST",
        path=f"{_MANAGED}/access/check",
        keywords={"json": {"user": "dex~bob", "relation": "can_read_data"}},
        status=200,
        expected=[
            _Expected(action=AuditAction.ACCESS_SIMULATE, fields={"audit.grantee": "user:dex~bob", "audit.relation": "can_read_data", "audit.allowed": False})
        ],
    ),
    _Door(
        request_id="query",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/query",
        keywords={"json": _QUERY},
        status=200,
        expected=[_Expected(action=AuditAction.READ_DATA, fields={"audit.columns": "id", "audit.version": 1})],
    ),
    _Door(
        request_id="explain",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/explain_plan",
        keywords={"json": {"query": _QUERY}},
        status=200,
        expected=[_Expected(action=AuditAction.READ_DATA, fields={"audit.columns": "id", "audit.version": 1})],
    ),
    _Door(
        request_id="analyze",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/analyze_plan",
        keywords={"json": _QUERY},
        status=200,
        expected=[_Expected(action=AuditAction.READ_DATA, fields={"audit.columns": "id", "audit.version": 1})],
    ),
    _Door(
        request_id="count",
        caller="alice",
        method="POST",
        path=f"{_TABLE}/count_rows",
        keywords={"json": {}},
        status=200,
        expected=[_Expected(action=AuditAction.READ_DATA, fields={"audit.columns": "all", "audit.version": 1})],
    ),
    _Door(
        request_id="changes",
        caller="alice",
        method="POST",
        path=f"{_MANAGED}/changes",
        keywords={"json": {"begin_version": 0, "columns": ["id"]}},
        status=200,
        expected=[_Expected(action=AuditAction.READ_DATA, fields={"audit.columns": "id", "audit.version": 1})],
    ),
    _Door(
        request_id="blob",
        caller="alice",
        method="GET",
        path=f"{_MANAGED}/blobs?column=payload&row=0",
        keywords={},
        status=200,
        expected=[
            _Expected(
                action=AuditAction.READ_DATA,
                fields={"audit.columns": "payload", "audit.version": 1, "audit.row": 0, "audit.offset": 0, "audit.length": len(_PAYLOAD)},
            )
        ],
    ),
    _Door(
        request_id="vend",
        caller="alice",
        method="POST",
        path=f"{_MANAGED}/credentials",
        keywords={"json": {}},
        status=200,
        expected=[_Expected(action=AuditAction.VEND_CREDENTIALS, fields={"audit.outcome": "success"})],
    ),
    _Door(
        request_id="refusal",
        caller="bob",
        method="POST",
        path=f"{_TABLE}/describe",
        keywords={"json": {}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.table": _NAME})],
    ),
    _Door(
        request_id="refusal-of-an-absent-name",
        caller="bob",
        method="POST",
        path=f"/v1/table/{_ABSENT}/describe",
        keywords={"json": {}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.table": _ABSENT})],
    ),
    _Door(
        request_id="refused-grant",
        caller="bob",
        method="POST",
        path=f"{_MANAGED}/access/grant",
        keywords={"json": {"user": "dex~carol", "relation": "reader"}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.table": _NAME, "audit.grantee": "user:dex~carol"})],
    ),
    _Door(
        request_id="refused-grant-to-nobody",
        caller="bob",
        method="POST",
        path=f"{_MANAGED}/access/grant",
        keywords={"json": {"user": "nobody" * 50, "relation": "reader"}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.grantee": ("nobody" * 50)[:200]})],
    ),
    _Door(
        request_id="refused-revoke",
        caller="bob",
        method="POST",
        path=f"{_MANAGED}/access/revoke",
        keywords={"json": {"user": "dex~carol", "relation": "reader"}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.table": _NAME, "audit.grantee": "user:dex~carol"})],
    ),
    _Door(
        request_id="refused-member",
        caller="bob",
        method="PUT",
        path="/management/v1/projects/acme/members",
        keywords={"json": {"user": "dex~carol", "relation": "member"}},
        status=403,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.grantee": "user:dex~carol"})],
    ),
    _Door(
        request_id="refused-assignee",
        caller="bob",
        method="PUT",
        path=f"/management/v1/projects/acme/roles/{_ROLE}/assignees",
        keywords={"json": {"user": "dex~carol"}},
        status=404,
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny", "audit.grantee": "user:dex~carol"})],
    ),
    _Door(
        request_id="grant",
        caller="alice",
        method="POST",
        path=f"{_MANAGED}/access/grant",
        keywords={"json": {"user": "user:dex~bob", "relation": "reader"}},
        status=200,
        expected=[
            _Expected(action=AuditAction.ACCESS_GRANT, fields={"audit.outcome": "success"}),
            _Expected(action=AuditAction.ACCESS_TUPLE_WRITE, fields={"audit.outcome": "success"}),
        ],
    ),
    _Door(
        request_id="erasure",
        caller="alice",
        method="POST",
        path=f"{_MANAGED}/erasure",
        keywords={"json": {"predicate": "id = 1"}},
        status=202,
        expected=[
            _Expected(action=AuditAction.ERASURE_OBLIGATION_RECORDED, fields={"audit.outcome": "success"}),
            _Expected(action=AuditAction.ERASURE_REF_OBLIGED, fields={"audit.ref": "main"}),
        ],
    ),
]


class _StsVendor:
    """The store's STS exchange, which a catalog on local files does not have. It issues a credential for every vend."""

    def vend(
        self,
        *,
        table_location: str,
        tier: Tier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        return VendedSession(
            key_pair=S3KeyPair(access_key_id=f"AK-{tier}", secret_access_key=SecretStr("SK")), endpoint=None, region="us-east-1", expires_at_millis=1
        )

    def store_options(self) -> StorageOptions | None:
        return lance_storage_options("", None, "us-east-1")


def _trail(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The fields of each `lance.audit` record caplog holds."""
    return [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.name == AUDIT_LOGGER]


def _route_of(door: _Door) -> str:
    """The door's method and route template."""
    template = door.path.split("?")[0]
    for name, parameter in _PARAMETERS.items():
        template = template.replace(name, parameter)
    return f"{door.method} {template}"


def test_every_door_leaves_a_record_in_the_vocabulary_and_every_read_names_what_it_read(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
) -> None:
    catalog = governed_catalog
    catalog.client.app.dependency_overrides[get_vendor] = _StsVendor
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    for door in _CORPUS:
        headers = {**catalog.bearer(door.caller), **traceparent_named(door.request_id), **door.keywords.get("headers", {})}
        answer = catalog.client.request(door.method, door.path, headers=headers, **{k: v for k, v in door.keywords.items() if k != "headers"})
        assert answer.status_code == door.status, f"{door.request_id}: {answer.status_code} {answer.text}"

    published = json.loads(_PUBLISHED.read_text(encoding="utf-8"))
    record_schemas = {
        definition["properties"]["audit.action"]["const"]: Draft202012Validator({"$defs": published["$defs"], **definition}, format_checker=FormatChecker())
        for definition in published["$defs"].values()
        if "properties" in definition
    }
    assert record_schemas.keys() == set(AuditAction)
    outside = [(r["audit.action"], error.message) for r in _trail(caplog) for error in record_schemas[r["audit.action"]].iter_errors(r)]
    assert outside == [], "records outside the published schema"
    ids = [UUID(r["audit.id"]) for r in _trail(caplog)]
    assert {one.version for one in ids} == {7}
    assert len(set(ids)) == len(ids), "records sharing an id"
    assert [r for r in _trail(caplog) if not r["audit.subject"]] == [], "records naming no subject"
    by_request = {door.request_id: [r for r in _trail(caplog) if r["audit.trace_id"] == trace_named(door.request_id)] for door in _CORPUS}
    unauthenticated = [rid for rid, records in by_request.items() if not any(r["audit.action"] == AuditAction.AUTHN for r in records)]
    assert unauthenticated == [], "requests whose trail holds no authentication record"
    unverdicted = [rid for rid, records in by_request.items() if not any(r["audit.outcome"] in {"allow", "deny"} for r in records)]
    assert unverdicted == [], "requests whose trail holds no authorization verdict"
    # A door is named by its method and route template. Authentication is judged before routing, so its record names none.
    doors = {door.request_id: _route_of(door) for door in _CORPUS}
    routed = {rid: {r["audit.route"] for r in records if r["audit.action"] != AuditAction.AUTHN} for rid, records in by_request.items()}
    misnamed = {rid: sorted(named) for rid, named in routed.items() if named != {doors[rid]}}
    assert misnamed == {}, "requests whose records do not name the door they came through"
    missing = [
        (door.request_id, expected.action.value, expected.fields)
        for door in _CORPUS
        for expected in door.expected
        if not any(r["audit.action"] == expected.action and expected.fields.items() <= r.items() for r in by_request[door.request_id])
    ]
    assert missing == [], "doors that left no record, or one without what it must name"
    # A query joins on the object the table's grants are held by. The write judge rules on a create before the table has
    # one, so that record names the address.
    trail = _trail(caplog)
    uuid = catalog.client.post(f"{_TABLE}/describe", headers=catalog.bearer("alice"), json={}).json()["properties"][UUID_PROPERTY]
    acted_on = {
        r["audit.resource"] for r in trail if r["audit.action"] != AuditAction.WRITE_JUDGE and (uuid in r["audit.resource"] or _NAME in r["audit.resource"])
    }
    assert acted_on == {f"table:{uuid}"}, "records naming the table other than by its object"
    assert {r.get("audit.table") for r in trail if r["audit.action"] == AuditAction.READ_DATA} == {_NAME}, "reads that do not name the table they read"


@pytest.mark.parametrize(
    ("door", "recorded"),
    [
        pytest.param("create", {"audit.action": AuditAction.ACCESS_GRANT, "audit.reason": "project_created"}, id="a-projects-create"),
        pytest.param("declare", {"audit.action": AuditAction.PROJECT_CREATE, "audit.resource": "project:acme"}, id="a-declared-projects-create"),
        pytest.param("delete", {"audit.action": AuditAction.ACCESS_REVOKE, "audit.reason": "project_deleted"}, id="a-projects-delete"),
    ],
)
def test_a_projects_door_names_its_caller_as_every_other_door_does(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    door: str,
    recorded: dict[str, str],
) -> None:
    """A query by subject finds all one caller did only if every door spells that caller alike.

    A create that declares the project as git's seeds no admin, so the project gets a record of its own.
    """
    catalog = governed_catalog
    catalog.store.write((catalog.person("alice"), "admin", "estate:rask"))
    catalog.store.write((catalog.person("alice"), "operator", "estate:rask"))
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    conforming = {r["audit.subject"] for r in _trail(caplog) if r["audit.action"] == AuditAction.AUTHZ}
    assert len(conforming) == 1, conforming
    if door == "delete":
        assert catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("alice")).status_code == 200
    caplog.clear()

    answer = (
        catalog.client.delete("/management/v1/projects/acme", headers=catalog.bearer("alice"))
        if door == "delete"
        else catalog.client.post(
            "/management/v1/projects", json={"id": "acme", **({"managed_by": "git"} if door == "declare" else {})}, headers=catalog.bearer("alice")
        )
    )

    assert answer.status_code == 200, answer.text
    assert [r["audit.subject"] for r in _trail(caplog) if recorded.items() <= r.items()] == [*conforming]
    assert {r["audit.subject"] for r in _trail(caplog)} == conforming


@pytest.fixture
def unauthenticated_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The catalog with authentication off, as `RASK_INSECURE_ALLOW_UNAUTHENTICATED` serves it."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    app.dependency_overrides[get_vendor] = _StsVendor
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_a_caller_no_door_verified_is_named_anonymous_at_every_door(unauthenticated_catalog: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """One name lets a query find all that unverified callers did, and blames no service that never acted."""
    client = unauthenticated_catalog
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    assert client.post(f"{_TABLE}/create", content=_ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}).status_code == 200
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    for path, body in ((f"{_TABLE}/query", _QUERY), (f"{_MANAGED}/credentials", {}), (f"{_TABLE}/describe", {})):
        answer = client.post(path, json=body)
        assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"

    named = {(r["audit.action"], r["audit.subject"]) for r in _trail(caplog)}
    assert {action for action, _ in named} >= {AuditAction.READ_DATA, AuditAction.VEND_CREDENTIALS}, named
    assert {subject for _, subject in named} == {"anonymous"}, named
