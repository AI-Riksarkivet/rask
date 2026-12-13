"""Every door a caller drives leaves a record in the closed audit vocabulary, and every data read says what it read ([[LH-231]]).

The trail exists to answer "who did what to which table, and was it allowed" by a query over its fields. That only
holds while every record carries the format it was written in, an action and an outcome from the closed vocabularies,
the subject it was made for and the request it was made under, and while every door keeps emitting. So one corpus of
requests is driven through the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding
([[LH-235]]): a create, a describe, every door that reads rows, a credential vend, a refusal, a grant and an erasure, whose
obligation is recorded once per ref it covers. The trail they leave is judged as a compliance query would read it, so a door that stops emitting, emits outside the vocabulary, or
reads without naming its columns and version fails here.
"""

import logging
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance import blob_array, blob_field
from pydantic import BaseModel, SecretStr

from catalog.api.dependencies import get_vendor
from catalog.core.vending import TableRecords, Tier, VendedSession
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_FORMAT, AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from tests.traces import trace_named, traceparent_named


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


class _Expected(BaseModel):
    """A record a door's trail must hold: its action and the fields it must carry."""

    action: AuditAction
    fields: dict[str, str | int]


class _Door(BaseModel):
    """One request of the corpus, as a caller sends it, the status it answers and what its trail must hold."""

    request_id: str
    caller: str
    method: str
    path: str
    keywords: dict[str, Any]
    status: int
    expected: list[_Expected]


#: The corpus, in the order it is sent. A read names the columns and the version it served; the change feed is read at
#: the head, so its record names the version it resolved rather than one the caller sent.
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
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "allow"})],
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
        expected=[_Expected(action=AuditAction.AUTHZ, fields={"audit.outcome": "deny"})],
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
    """The store's STS exchange, the one collaborator a ``dir`` estate cannot run: it issues a credential for every vend."""

    def vend(
        self,
        *,
        table_location: str,
        tier: Tier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
        records: TableRecords | None = None,
    ) -> VendedSession | None:
        return VendedSession(
            key_pair=S3KeyPair(access_key_id=f"AK-{tier}", secret_access_key=SecretStr("SK")), endpoint=None, region="us-east-1", expires_at_millis=1
        )


def _trail(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The ``lance.audit`` records caplog holds, each as the flat field set a compliance query reads."""
    return [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.name == AUDIT_LOGGER]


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

    outside = [
        r
        for r in _trail(caplog)
        if r.get("audit.format") != AUDIT_FORMAT or r.get("audit.action") not in set(AuditAction) or r.get("audit.outcome") not in set(AuditOutcome)
    ]
    assert outside == [], "records outside the format or the closed vocabularies"
    assert [r for r in _trail(caplog) if not r["audit.subject"]] == [], "records naming no subject"
    by_request = {door.request_id: [r for r in _trail(caplog) if r["audit.trace_id"] == trace_named(door.request_id)] for door in _CORPUS}
    unauthenticated = [rid for rid, records in by_request.items() if not any(r["audit.action"] == AuditAction.AUTHN for r in records)]
    assert unauthenticated == [], "requests whose trail holds no authentication record"
    unverdicted = [rid for rid, records in by_request.items() if not any(r["audit.outcome"] in {"allow", "deny"} for r in records)]
    assert unverdicted == [], "requests whose trail holds no authorization verdict"
    # Every record made once the request was routed names the door it came through, by its method and route template,
    # never the path it was sent; its authentication is judged before routing, before its body is read.
    doors = {door.request_id: f"{door.method} {door.path.split('?')[0].replace(_NAME, '{id}')}" for door in _CORPUS}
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
    # A record of an act on the table names it by the object its grants are held by, the one spelling a compliance query
    # joins on, and a read names the table by its name besides; the write judge rules on the create's address before the
    # table has an object, so its record names the address.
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
    """A query of the trail by subject finds everything one caller did only while every door names that caller in one
    spelling: a project's create and delete, which grant and revoke on the tenant, name their caller as the namespace
    create does, and no record either door leaves names anyone else. A create that declares the project as git's seeds
    no admin, so the project it made is a record of its own, naming the project, under the identity that declared it."""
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
    """The catalog on a real ``dir`` namespace with authentication off, as an estate run with
    `RASK_INSECURE_ALLOW_UNAUTHENTICATED` serves it: no door verifies a caller."""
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
    """With authentication off no caller is verified, and the trail names every such caller one way, ``anonymous``, so a
    query by subject finds all an unverified caller did, and no record names a service that never acted: a read of rows,
    a credential vend and a describe that vends each name it."""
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
