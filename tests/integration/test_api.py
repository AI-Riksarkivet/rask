"""How the catalog's doors read a request, answer it, and answer when something fails.

`real_ns_client` stands on real pylance. `client` stands on a fake backend, so a test with it says nothing about Lance.
"""

import json
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import anyio
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance.namespace import DirectoryNamespace
from lance_namespace import (
    CreateNamespaceResponse,
    DescribeTableResponse,
    LanceNamespace,
    RegisterTableRequest,
    RegisterTableResponse,
)
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.dependencies import get_lineage_emitter
from catalog.services import table_bases
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.features import DATA_STORAGE_VERSION_KEY, STABLE_ROW_IDS_KEY
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.app_state import app_of
from tests.callers import person
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_statements import statements_naming
from tests.lineage_emitter_double import LineageEmitterDouble
from tests.postgres_server import PostgresDatabase


ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}


def test_schema_metadata_flat_map_keeps_keys_named_like_envelope_fields(real_ns_client: TestClient) -> None:
    """The whole body is the caller's metadata, so a key named `id` is data as well."""
    _ensure_namespace(real_ns_client, "lance_catalog$db1")
    assert real_ns_client.post("/v1/table/lance_catalog$db1$users/create", content=_ONE_ROW, headers=ARROW_STREAM).status_code == 200

    resp = real_ns_client.post("/v1/table/lance_catalog$db1$users/schema_metadata/update", json={"id": "row-key", "owner": "alice"})

    assert resp.status_code == 200, resp.text
    location = real_ns_client.post("/v1/table/lance_catalog$db1$users/describe", json={}).json()["location"]
    assert {key: lance.dataset(location).schema.metadata[key.encode()].decode() for key in ("id", "owner")} == {"id": "row-key", "owner": "alice"}


def test_create_namespace_routes_with_body_and_id(client: TestClient, fake_ns: MagicMock) -> None:
    fake_ns.create_namespace.return_value = CreateNamespaceResponse(properties={"team": "ml"})
    resp = client.post("/v1/namespace/lance_catalog$child/create", json={"properties": {"team": "ml"}})
    assert resp.status_code == 200
    req = fake_ns.create_namespace.call_args.args[0]
    assert req.id == ["lance_catalog", "child"]
    assert {key: value for key, value in req.properties.items() if key != UUID_PROPERTY} == {"team": "ml"}
    assert resp.json() == {"properties": {"team": "ml"}}


def _ensure_namespace(client: TestClient, name: str) -> None:
    """Creates a namespace. A table cannot be created in one that does not exist."""
    assert client.post(f"/v1/namespace/{name}/create", json={}).status_code == 200


def test_create_table_passes_arrow_bytes_through(real_ns_client: TestClient) -> None:
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    body = encode_arrow_stream(pa.table({"id": [1, 2, 3]}))
    resp = real_ns_client.post("/v1/table/lance_catalog$db$t/create?mode=overwrite", content=body, headers=ARROW_STREAM)
    assert resp.status_code == 200

    described = real_ns_client.post("/v1/table/lance_catalog$db$t/describe", json={"load_detailed_metadata": True})
    assert described.status_code == 200
    ds = lance.dataset(described.json()["location"])
    assert ds.count_rows() == 3
    # The file version and the stable row ids can only be chosen at create.
    assert ds.data_storage_version == "2.2"
    assert ds.has_stable_row_ids


def test_a_register_the_catalog_cannot_judge_for_a_fault_of_its_own_is_no_outage(
    real_ns_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage (code 17) asks the caller to try again. A defect in the catalog (18) does not go away by trying again."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "judged"), data_storage_version="2.2", enable_stable_row_ids=True)

    def faulty(*_args: object, **_kwargs: object) -> None:
        raise TypeError("a defect in the judge")

    monkeypatch.setattr(table_bases, "registered_dataset_facts", faulty)
    as_a_caller_sees_it = TestClient(real_ns_client.app, raise_server_exceptions=False)
    as_a_caller_sees_it.portal = real_ns_client.portal

    refused = as_a_caller_sees_it.post("/v1/table/lance_catalog$db$judged/register", json={"location": "judged"})

    assert (refused.status_code, refused.json()["code"]) == (500, 18), refused.text
    assert real_ns_client.post("/v1/table/lance_catalog$db$judged/describe", json={}).status_code == 404


def test_describe_answers_the_file_format_the_table_was_written_at(real_ns_client: TestClient, tmp_path: Path) -> None:
    """A client that commits its own files must write them at the table's file version, and learns it here.

    The table is at 2.1, which the catalog itself never writes, so the answer can only come from the table.
    """
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "legacy"), data_storage_version="2.1", enable_stable_row_ids=True)
    registered = real_ns_client.post("/v1/table/lance_catalog$db$legacy/register", json={"location": "legacy"})
    assert registered.status_code == 200, registered.text

    described = real_ns_client.post("/v1/table/lance_catalog$db$legacy/describe", json={"load_detailed_metadata": True})

    detailed = described.json()["metadata"]
    assert (described.status_code, detailed[DATA_STORAGE_VERSION_KEY], detailed[STABLE_ROW_IDS_KEY]) == (200, "2.1", "true"), described.text


_ONE_ROW = encode_arrow_stream(pa.table({"id": [1]}))


def test_merge_insert_reads_its_query_params_as_the_spec_states_them(real_ns_client: TestClient) -> None:
    """A repeated `on` is one key of several columns, and a row that matches nothing is not inserted unless asked for.

    `(9, 3)` and `(3, 9)` each share one column with `(3, 3)`, so a door that read the columns as separate keys would
    update that row. The filter lets row 1 be updated and not row 2.
    """
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    target = encode_arrow_stream(
        pa.table({"id": pa.array([1, 2, 3], pa.int64()), "rev": pa.array([1, 2, 3], pa.int64()), "score": pa.array([0.9, 0.1, 0.9]), "label": ["a", "b", "c"]})
    )
    assert real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=target, headers=ARROW_STREAM).status_code == 200
    source = encode_arrow_stream(
        pa.table(
            {
                "id": pa.array([1, 2, 9, 3], pa.int64()),
                "rev": pa.array([1, 2, 3, 9], pa.int64()),
                "score": pa.array([0.9, 0.1, 0.5, 0.5]),
                "label": ["A", "B", "C", "D"],
            }
        )
    )

    resp = real_ns_client.post(
        "/v1/table/lance_catalog$db$t/merge_insert?on=id&on=rev&when_matched_update_all_filt=target.score > 0.5&use_index=true",
        content=source,
        headers=ARROW_STREAM,
    )

    assert resp.status_code == 200, resp.text
    assert (resp.json()["num_updated_rows"], resp.json()["num_inserted_rows"]) == (1, 0)
    location = real_ns_client.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["location"]
    assert sorted(lance.dataset(location).to_table(columns=["id", "rev", "label"]).to_pylist(), key=lambda row: (row["id"], row["rev"])) == [
        {"id": 1, "rev": 1, "label": "A"},
        {"id": 2, "rev": 2, "label": "b"},
        {"id": 3, "rev": 3, "label": "c"},
    ]


def test_a_branchs_version_list_serves_its_own_versions_in_the_order_asked(real_ns_client: TestClient) -> None:
    """Main has versions 1 to 4. `exp` was cut at 2 and has a 3 of its own, and lists from the version it was cut at."""

    def one_row(value: int) -> bytes:
        return encode_arrow_stream(pa.table({"id": pa.array([value], pa.int64())}))

    table = "/v1/table/lance_catalog$db$t"
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    assert real_ns_client.post(f"{table}/create", content=one_row(1), headers=ARROW_STREAM).status_code == 200
    assert real_ns_client.post(f"{table}/insert", content=one_row(2), headers=ARROW_STREAM).status_code == 200
    assert real_ns_client.post(f"{table}/branches/create", json={"name": "exp"}).status_code == 200
    for value in (3, 4):
        assert real_ns_client.post(f"{table}/insert", content=one_row(value), headers=ARROW_STREAM).status_code == 200
    assert real_ns_client.post(f"{table}/insert?branch=exp", content=one_row(30), headers=ARROW_STREAM).status_code == 200

    listed = real_ns_client.post(f"{table}/version/list?descending=true&branch=exp")

    assert listed.status_code == 200, listed.text
    assert [v["version"] for v in listed.json()["versions"]] == [3, 2]


def test_exists_returns_200_with_no_body(client: TestClient) -> None:
    """The spec promises no content, and a FastAPI route that returns `None` would answer the JSON `null`."""
    for door in ("/v1/table/lance_catalog$db$t/exists", "/v1/namespace/lance_catalog$db/exists"):
        resp = client.post(door)
        assert resp.status_code == 200, door
        assert resp.content == b"", (door, resp.headers.get("content-type"), resp.content)


def test_backend_stub_message_maps_to_unsupported(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A backend says only in the text of its error that it lacks an operation. The spec's status for that is 406."""

    def lacking(_ns: DirectoryNamespace, _request: RegisterTableRequest) -> RegisterTableResponse:
        raise RuntimeError("register_table not implemented")

    _ensure_namespace(real_ns_client, "lance_catalog$db")
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "db-t"), data_storage_version="2.2", enable_stable_row_ids=True)
    monkeypatch.setattr(DirectoryNamespace, "register_table", lacking)
    resp = real_ns_client.post("/v1/table/lance_catalog$db$t/register", json={"location": "db-t"})
    assert resp.status_code == 406
    assert resp.json()["status"] == 406


@pytest.fixture
def forked(real_ns_client: TestClient) -> tuple[TestClient, str]:
    """A table whose version 3 holds the ids 1, 2, 3 on main and 1, 2, 10 on the branch `exp`; and its location."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    table = "/v1/table/lance_catalog$db$t"

    def ok(path: str, **kwargs: Any) -> None:
        answered = real_ns_client.post(f"{table}/{path}", **kwargs)
        assert answered.status_code == 200, f"{path}: {answered.status_code} {answered.text}"

    ok("create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM)
    ok("insert", content=encode_arrow_stream(pa.table({"id": [2]})), headers=ARROW_STREAM)
    ok("branches/create", json={"name": "exp"})
    ok("insert?branch=exp", content=encode_arrow_stream(pa.table({"id": [10]})), headers=ARROW_STREAM)
    ok("insert", content=encode_arrow_stream(pa.table({"id": [3]})), headers=ARROW_STREAM)
    described = real_ns_client.post(f"{table}/describe", json={})
    return real_ns_client, described.json()["table_uri"]


@pytest.mark.parametrize(
    ("door", "body", "ref", "ids"),
    [
        pytest.param("branches/create", {"name": "m"}, ("m", None), [1, 2, 3], id="branch-from-latest-main"),
        pytest.param("branches/create", {"name": "v2", "from_version": 2}, ("v2", None), [1, 2], id="branch-from-a-main-version"),
        pytest.param("branches/create", {"name": "x", "from_branch": "exp", "from_version": 3}, ("x", None), [1, 2, 10], id="branch-from-a-branch-version"),
        pytest.param("tags/create", {"tag": "rc", "version": 3, "branch": "exp"}, "rc", [1, 2, 10], id="tag-on-a-branch-version"),
    ],
)
def test_a_ref_is_made_on_the_version_its_request_names(
    forked: tuple[TestClient, str], door: str, body: dict[str, object], ref: tuple[str, None] | str, ids: list[int]
) -> None:
    client, location = forked

    made = client.post(f"/v1/table/lance_catalog$db$t/{door}", json=body)

    assert made.status_code == 200, made.text
    assert sorted(lance.dataset(location).checkout_version(ref).to_table(columns=["id"]).column("id").to_pylist()) == ids


def test_a_branch_is_listed_with_the_version_it_was_cut_from(forked: tuple[TestClient, str]) -> None:
    client, _location = forked

    listed = client.post("/v1/table/lance_catalog$db$t/branches/list", json={})

    assert listed.status_code == 200, listed.text
    assert {name: branch["parentVersion"] for name, branch in listed.json()["branches"].items()} == {"exp": 2}


@pytest.mark.parametrize("door", ["version/describe", "describe"])
def test_a_version_nobody_wrote_is_the_specs_version_not_found(forked: tuple[TestClient, str], door: str) -> None:
    """The backend's own describe confirms any version number it is given, so the door must open the version itself."""
    client, _location = forked

    described = client.post(f"/v1/table/lance_catalog$db$t/{door}", json={"version": 99})

    assert (described.status_code, described.json()["code"]) == (404, 11), described.text


class _NativePanic(BaseException):
    """Stands in for a panic in pylance, whose class no module exports. It derives from `BaseException`, as this does, so
    `except Exception` does not catch it."""


@pytest.mark.parametrize(
    ("where", "counted"),
    [
        pytest.param("catalog.services.tables.versions.open_resolved_dataset", None, id="the-pinned-open"),
        pytest.param("catalog.services.tables.versions.manifest_bytes.commit_time", None, id="the-commit-time"),
        pytest.param("catalog.services.tables.versions.facet_fields", None, id="the-schema-facet"),
        pytest.param("catalog.api.dependencies.namespace_for_warehouse", None, id="the-uuid-connection"),
        pytest.param("lance.LanceDataset.read_transaction", "committed_files_unrecorded", id="the-landed-transaction"),
        pytest.param("catalog.services.committed_files.added", "committed_files_unrecorded", id="the-landed-files"),
    ],
)
def test_a_committed_write_whose_read_back_panics_answers_committed(
    real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str, counted: str | None
) -> None:
    """The door reads the table back after its commit. A 500 there would make the caller write the same rows again."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    assert (
        real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200
    )

    def _panics(*_args: object, **_kwargs: object) -> object:
        raise _NativePanic("called `Result::unwrap()` on an `Err` value")

    # Patched where the read-back looks it up, so that what the door does before its commit still works.
    monkeypatch.setattr(where, _panics)
    as_a_caller_sees_it = TestClient(real_ns_client.app, raise_server_exceptions=False)
    as_a_caller_sees_it.portal = real_ns_client.portal

    inserted = as_a_caller_sees_it.post("/v1/table/lance_catalog$db$t/insert", content=encode_arrow_stream(pa.table({"id": [2, 3]})), headers=ARROW_STREAM)

    location = real_ns_client.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["location"]
    assert (inserted.status_code, inserted.json().get("version"), lance.dataset(location).count_rows()) == (200, 2, 3), inserted.text
    assert counted is None or any(record.getMessage() == counted for record in caplog.records), [record.getMessage() for record in caplog.records]


def test_a_create_whose_table_ended_before_its_files_were_recorded_counts_them_unrecorded(
    real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:

    async def ended(*_args: object, **_kwargs: object) -> bool:
        return False

    _ensure_namespace(real_ns_client, "lance_catalog$db")
    monkeypatch.setattr("lakehouse.records.committed_files.record", ended)

    created = real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM)

    assert (created.status_code, [record.getMessage() for record in caplog.records].count("committed_files_unrecorded")) == (200, 1), created.text


def _panic_once_after(monkeypatch: pytest.MonkeyPatch, committed: str, read: str) -> None:
    """Makes the first backend call `read` that follows the call `committed` panic, and no other."""
    from catalog.core import native

    real, seen = native.call, {"committed": False, "panicked": False}

    def call(ns: LanceNamespace, method_name: str, *args: object) -> object:
        if method_name == committed:
            seen["committed"] = True
        elif method_name == read and seen["committed"] and not seen["panicked"]:
            seen["panicked"] = True
            raise _NativePanic("called `Result::unwrap()` on an `Err` value")
        return real(ns, method_name, *args)

    monkeypatch.setattr(native, "call", call)


class _ListingPanics:
    """The module `refs`, with a branch listing that panics."""

    def __getattr__(self, name: str) -> object:
        from catalog.services.tables import refs

        if name == "list_branches":
            raise _NativePanic("called `Result::unwrap()` on an `Err` value")
        return getattr(refs, name)


def _registered(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    lance.write_dataset(pa.table({"id": [1]}), str(root / "registered"), data_storage_version="2.2", enable_stable_row_ids=True)
    _panic_once_after(monkeypatch, "register_table", "describe_table")
    return client.post("/v1/table/lance_catalog$db$registered/register", json={"location": "registered"}), "lance_catalog$db$registered"


def _declared(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    _panic_once_after(monkeypatch, "register_table", "describe_table")
    return client.post("/v1/table/lance_catalog$db$declared/declare", json={}), "lance_catalog$db$declared"


def _branched(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    assert client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200
    monkeypatch.setattr("catalog.api.v1.endpoints.branches.refs", _ListingPanics())
    return client.post("/v1/table/lance_catalog$db$t/branches/create", json={"name": "b"}), "lance_catalog$db$t"


def _undropped(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    from catalog.core.config import get_settings

    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "1")
    get_settings.cache_clear()
    assert client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/drop", json={}).status_code == 200
    monkeypatch.setattr("catalog.core.namespace.registered_dataset_facts", lambda *_a, **_k: _panics_now())
    return client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}), "lance_catalog$db$t"


def _authored_on_a_branch(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    from catalog.api.security import authenticate

    assert client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200
    assert client.post("/v1/table/lance_catalog$db$t/branches/create", json={"name": "b"}).status_code == 200
    caller = person(iss="https://idp.example", exp=2_000_000_000, iat=1_000_000_000)
    monkeypatch.setitem(app_of(client).dependency_overrides, authenticate, lambda: caller)
    monkeypatch.setattr("catalog.services.table_claims.DoorTable.record_author", lambda *_a, **_k: _panics_now())
    return client.post(
        "/v1/table/lance_catalog$db$t/insert?branch=b", content=encode_arrow_stream(pa.table({"id": [2]})), headers=ARROW_STREAM
    ), "lance_catalog$db$t"


class _InputResolvedOncePanics:
    """The module `table_claims`, which resolves the input `src` once, before the commit, and then panics.

    The announcement resolves it a second time.
    """

    def __init__(self) -> None:
        from catalog.services import table_claims

        self._real, self._seen = table_claims, 0

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def resolve(self, ns: LanceNamespace, database: Database, segments: list[str]) -> object:
        if segments == ["lance_catalog", "db", "src"]:
            self._seen += 1
            if self._seen > 1:
                raise _NativePanic("called `Result::unwrap()` on an `Err` value")
        return self._real.resolve(ns, database, segments)


def _read_from_a_branch(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    for table in ("src", "t"):
        assert (
            client.post(f"/v1/table/lance_catalog$db${table}/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code
            == 200
        )
    assert client.post("/v1/table/lance_catalog$db$src/branches/create", json={"name": "feed"}).status_code == 200
    run = {
        "x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07",
        "x-rask-job-namespace": "pipelines",
        "x-rask-job": "nightly",
        "x-rask-inputs": json.dumps([{"table": ["lance_catalog", "db", "src"], "version": 1, "branch": "feed"}]),
    }
    monkeypatch.setattr("catalog.api.dependencies.table_claims", _InputResolvedOncePanics())
    return client.post(
        "/v1/table/lance_catalog$db$t/insert", content=encode_arrow_stream(pa.table({"id": [2]})), headers={**ARROW_STREAM, **run}
    ), "lance_catalog$db$t"


def _created(client: TestClient, monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Any, str]:
    from catalog.services.tables import versions

    real, calls = versions.facet_fields, []

    def second_panics(schema: pa.Schema) -> object:
        # The first call is for the table read back, the second for the rows the caller sent.
        calls.append(schema)
        if len(calls) == 2:
            _panics_now()
        return real(schema)

    monkeypatch.setattr(versions, "facet_fields", second_panics)
    return client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM), "lance_catalog$db$t"


def _panics_now() -> None:
    raise _NativePanic("called `Result::unwrap()` on an `Err` value")


@pytest.mark.parametrize(
    ("act", "counted"),
    [
        pytest.param(_created, None, id="create-the-payload-schema-facet"),
        pytest.param(_registered, None, id="register-the-described-location"),
        pytest.param(_declared, None, id="declare-the-described-location"),
        pytest.param(_branched, None, id="branch-create-the-recorded-parent"),
        pytest.param(_undropped, None, id="undrop-the-file-version-flags"),
        pytest.param(_authored_on_a_branch, "commit_author_unrecorded", id="insert-the-author-record"),
        pytest.param(_read_from_a_branch, None, id="insert-the-input-branch-incarnation"),
    ],
)
def test_a_door_whose_read_after_its_commit_panics_answers_committed(
    real_ns_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    act: Callable[[TestClient, pytest.MonkeyPatch, Path], tuple[Any, str]],
    counted: str | None,
) -> None:
    """A 500 for a change that was made would have the caller make it again."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    as_a_caller_sees_it = TestClient(real_ns_client.app, raise_server_exceptions=False)
    as_a_caller_sees_it.portal = real_ns_client.portal

    answered, table = act(as_a_caller_sees_it, monkeypatch, tmp_path)

    described = real_ns_client.post(f"/v1/table/{table}/describe", json={})
    assert (answered.status_code, described.status_code) == (200, 200), answered.text
    assert counted is None or any(record.getMessage() == counted for record in caplog.records), [record.getMessage() for record in caplog.records]


def test_an_exist_ok_create_that_keeps_a_table_announces_the_tables_own_schema(real_ns_client: TestClient) -> None:
    """The caller sends rows of another schema. They are not written, so nobody may be told of that schema."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    assert real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=_ONE_ROW, headers=ARROW_STREAM).status_code == 200
    told = LineageEmitterDouble()
    app_of(real_ns_client).dependency_overrides[get_lineage_emitter] = lambda: told

    kept = real_ns_client.post(
        "/v1/table/lance_catalog$db$t/create?mode=exist_ok", content=encode_arrow_stream(pa.table({"other": ["x"]})), headers=ARROW_STREAM
    )

    assert (kept.status_code, kept.json()["version"]) == (200, 1), kept.text
    assert [(write["version"], [field["name"] for field in write["schema_fields"]]) for write in told.writes] == [(1, ["id"])]


def test_a_declaration_is_announced_with_no_version_at_the_location_it_reserved(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    told = LineageEmitterDouble()
    monkeypatch.setattr(app_of(real_ns_client).state, "lineage_emitter", told)

    declared = real_ns_client.post("/v1/table/lance_catalog$db$t/declare", json={})

    assert declared.status_code == 200, declared.text
    assert [(write["operation"], write["version"], write["source_uri"]) for write in told.writes] == [("declare_table", None, declared.json()["location"])]


def test_request_validation_on_a_spec_route_maps_to_400_problem_json(client: TestClient) -> None:
    """FastAPI answers 422 by itself, a status the spec does not have. The body here lacks the required `updates`."""
    resp = client.post("/v1/table/lance_catalog$db$t/update", json={})
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["title"] == "Validation Error"


def test_alter_columns_converts_json_arrow_type_to_pyarrow(real_ns_client: TestClient) -> None:
    """A caller can send a type as DescribeTable spells it. `large_text`, `large_items` and `stamp_ms` are there to be
    described. Case does not matter, `boolean` is read as `bool`, and `double` is refused, as Lance's own parser does it.
    """
    # Every change here is a cast that pylance can perform.
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    rows = pa.table(
        {
            "embedding": pa.array([0.5, 1.5], pa.float32()),
            "text": pa.array(["a", "b"], pa.string()),
            "large_text": pa.array(["a", "b"], pa.large_string()),
            "items": pa.array([[1], [2]], pa.list_(pa.int32())),
            "large_items": pa.array([[1], [2]], pa.large_list(pa.int32())),
            "count": pa.array([1, 2], pa.int32()),
            "flag": pa.array([True, False]),
            "stamp": pa.array([1, 2], pa.timestamp("s")),
            "stamp_ms": pa.array([1, 2], pa.timestamp("ms")),
        }
    )
    assert real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(rows), headers=ARROW_STREAM).status_code == 200
    described = real_ns_client.post("/v1/table/lance_catalog$db$t/describe", json={"load_detailed_metadata": True}).json()
    spelled = {field["name"]: field["type"] for field in described["schema"]["fields"]}
    alterations = [
        {"path": "embedding", "data_type": {"type": "float16"}},
        {"path": "text", "data_type": spelled["large_text"]},
        {"path": "items", "data_type": spelled["large_items"]},
        {"path": "count", "data_type": {"type": "INT64"}},
        {"path": "flag", "data_type": {"type": "boolean"}},
        {"path": "stamp", "data_type": spelled["stamp_ms"]},
    ]
    refused = real_ns_client.post("/v1/table/lance_catalog$db$t/alter_columns", json={"alterations": [{"path": "embedding", "data_type": {"type": "double"}}]})
    assert (refused.status_code, refused.json()["code"]) == (400, 13), refused.text
    resp = real_ns_client.post("/v1/table/lance_catalog$db$t/alter_columns", json={"alterations": alterations})
    assert resp.status_code == 200, resp.text
    schema = lance.dataset(described["location"]).schema
    assert [schema.field(name).type for name in ("embedding", "text", "items", "count", "flag", "stamp")] == [
        pa.float16(),
        pa.large_string(),
        pa.large_list(pa.int32()),
        pa.int64(),
        pa.bool_(),
        pa.timestamp("ms"),
    ]


def test_update_with_empty_updates_is_400(client: TestClient) -> None:
    resp = client.post("/v1/table/lance_catalog$db$t/update", json={"updates": []})
    assert resp.status_code == 400
    assert resp.json()["code"] == 13  # InvalidInput


def test_maintenance_policy_crud_round_trips(client: TestClient, fake_ns: MagicMock, claim_described: Callable[[str], str]) -> None:
    fake_ns.describe_table.return_value = DescribeTableResponse(location="s3://lance-test-root/u1_db1$users")
    users = claim_described("lance_catalog$db1$users")
    set_resp = client.post("/management/v1/table/lance_catalog$db1$users/policy/set", json={"retention_days": 7, "compact_interval_hours": 12})
    assert set_resp.status_code == 200, set_resp.text
    body = set_resp.json()
    assert body["uuid"] == users and body["retention_days"] == 7

    desc = client.post("/management/v1/table/lance_catalog$db1$users/policy/describe")
    assert (desc.status_code, desc.json()["compact_interval_hours"], desc.json()["set"]) == (200, 12, True)

    assert client.post("/management/v1/table/lance_catalog$db1$users/policy/delete").status_code == 200
    unset = client.post("/management/v1/table/lance_catalog$db1$users/policy/describe")
    assert (unset.status_code, unset.json()["uuid"], unset.json()["set"]) == (200, users, False)


def test_a_tables_policy_describe_says_what_governs_it_now(real_ns_client: TestClient) -> None:
    """The nearest policy governs alone. What the table's own leaves unset is the estate's default and not the value of
    its namespace. A policy that keeps a number of versions and names no age has no retention in days."""
    _ensure_namespace(real_ns_client, "lance_catalog$db")
    _ensure_namespace(real_ns_client, "lance_catalog$db$inner")
    table = "lance_catalog$db$inner$t"
    assert real_ns_client.post(f"/v1/table/{table}/create", content=_ONE_ROW, headers=ARROW_STREAM).status_code == 200

    def governing() -> tuple[bool, dict[str, Any]]:
        described = real_ns_client.post(f"/management/v1/table/{table}/policy/describe", json={}).json()
        return described["set"], described["effective"]

    steps = {"cleanup_enabled": True, "compact_enabled": True, "optimize_indices_enabled": True}
    assert governing() == (False, {"retention_days": 7, **steps})
    assert real_ns_client.post("/management/v1/namespace/lance_catalog$db/policy/set", json={"retain_versions": 2, "cleanup_enabled": True}).status_code == 200
    assert governing() == (False, {"kind": "namespace", "id": "lance_catalog$db", "retain_versions": 2, **steps})
    assert real_ns_client.post(f"/management/v1/table/{table}/policy/set", json={"compact_enabled": False}).status_code == 200
    assert governing() == (True, {"kind": "table", "id": table, "retention_days": 7, **steps, "compact_enabled": False})


@pytest.fixture
def pooling_two(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> PostgresDatabase:
    """The catalog's database with a pool of two, so that two requests can each hold a connection."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    return catalog_database


@pytest.mark.parametrize(
    ("meanwhile", "kept"),
    [
        pytest.param(
            "set", {"retain_versions": 5, "compact_enabled": False, "target_rows_per_fragment": 2048, "set": True}, id="a-waiting-set-merges-onto-the-first"
        ),
        pytest.param(
            "delete", {"retain_versions": None, "compact_enabled": None, "target_rows_per_fragment": None, "set": False}, id="a-waiting-delete-is-not-undone"
        ),
    ],
)
def test_a_policy_set_holds_its_row_so_a_request_landing_meanwhile_acts_after_it(
    pooling_two: PostgresDatabase, client: TestClient, fake_ns: MagicMock, monkeypatch: pytest.MonkeyPatch, meanwhile: str, kept: dict[str, object]
) -> None:
    """A set changes only the settings it names, so it reads the policy before it writes. The test stops the first set
    between the two. A second request must wait there, or the first would write back what it had read."""
    from catalog.services import maintenance_policies as kept_policies

    del fake_ns
    door = "/management/v1/namespace/lance_catalog$served/policy"
    assert client.post(f"{door}/set", json={"retain_versions": 5}).status_code == 200
    real_keep = kept_policies.keep_policy
    holding, released = threading.Event(), threading.Event()

    async def _the_first_holds_its_row(session: AsyncSession, kind: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — keep_policy's own
        if holding.is_set():
            return await real_keep(session, kind, **kwargs)
        read = session.exec

        async def _read_then_hold(statement: Any, *args: Any, **options: Any) -> Any:  # noqa: ANN401 — the session's own
            result = await read(statement, *args, **options)
            if not holding.is_set():
                holding.set()
                assert await anyio.to_thread.run_sync(released.wait, 20), "the test never released the first set"
            return result

        monkeypatch.setattr(session, "exec", _read_then_hold)
        return await real_keep(session, kind, **kwargs)

    monkeypatch.setattr(kept_policies, "keep_policy", _the_first_holds_its_row)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.post, f"{door}/set", json={"compact_enabled": False})
        assert holding.wait(20), "the first set never held its row"
        second = (
            pool.submit(client.post, f"{door}/set", json={"target_rows_per_fragment": 2048})
            if meanwhile == "set"
            else pool.submit(client.post, f"{door}/delete")
        )
        until_waiting_on_a_lock(pooling_two, 1, unless=second.done)
        released.set()
        answers = (first.result().status_code, second.result().status_code)

    described = client.post(f"{door}/describe").json()
    assert answers == (200, 200)
    assert {field: described.get(field) for field in kept} == kept, described


def test_namespace_policy_describe_answers_the_policy_its_set_door_wrote(client: TestClient, fake_ns: MagicMock, catalog_database: PostgresDatabase) -> None:
    """The stored policy also holds `scan_batch_size`, which no door defines. It is not answered, and the next set drops
    it."""
    uuid = fake_ns.describe_namespace.return_value.properties[UUID_PROPERTY]
    seeding.put_policy(catalog_database.url, {"kind": "namespace", "id": "lance_catalog$served", "uuid": uuid, "retention_days": 7, "scan_batch_size": 64})
    held = client.post("/management/v1/namespace/lance_catalog$served/policy/describe")
    assert (held.status_code, held.json()["retention_days"], "scan_batch_size" in held.json()) == (200, 7, False)

    set_answer = client.post("/management/v1/namespace/lance_catalog$served/policy/set", json={"retain_versions": 5})
    assert set_answer.status_code == 200, set_answer.text
    kept_row = seeding.read_policy(catalog_database.url, "namespace", uuid)
    assert kept_row is not None and "scan_batch_size" not in (kept_row.model_extra or {})

    described = client.post("/management/v1/namespace/lance_catalog$served/policy/describe")

    # A set writes the defaults into the policy too.
    kept = {"retention_days": 7, "retain_versions": 5, "compact_enabled": True, "cleanup_enabled": True, "optimize_indices_enabled": True}
    assert (described.status_code, described.json()) == (200, {"kind": "namespace", "id": "lance_catalog$served", "uuid": uuid, **kept, "set": True})


def test_a_policy_the_door_does_not_admit_is_refused_and_nothing_is_written(client: TestClient, fake_ns: MagicMock) -> None:
    """A misspelled setting must not be ignored, or the caller would believe that it applies."""
    del fake_ns
    answer = client.post("/management/v1/namespace/lance_catalog$served/policy/set", json={"retain_versions": 5, "retention_day": 7})

    assert answer.status_code == 400, answer.text
    assert answer.json()["code"] == 13
    assert [(error["field"], error["type"]) for error in answer.json()["errors"]] == [("body.retention_day", "extra_forbidden")]
    described = client.post("/management/v1/namespace/lance_catalog$served/policy/describe")
    assert (described.status_code, described.json()["set"]) == (200, False), "a refused set wrote a policy"


def test_project_policy_crud_round_trips(client: TestClient, catalog_database: PostgresDatabase) -> None:
    """The policy names the buckets of the project's own active warehouses, so of the three here only one."""
    seeding.put_project(catalog_database.url, {"id": "acme", "created_by": "seed"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "bucket": "acme-wh", "project": "acme", "status": "active"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-b", "bucket": "acme-old", "project": "acme", "status": "deactivated"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-c", "bucket": "other-wh", "project": "other", "status": "active"})

    set_resp = client.post("/management/v1/project/acme/policy/set", json={"retention_days": 90})
    assert set_resp.status_code == 200, set_resp.text
    body = set_resp.json()
    assert body["kind"] == "project" and body["buckets"] == ["acme-wh"] and body["retention_days"] == 90

    desc = client.post("/management/v1/project/acme/policy/describe")
    assert (desc.status_code, desc.json()["buckets"], desc.json()["set"]) == (200, ["acme-wh"], True)

    assert client.post("/management/v1/project/acme/policy/delete").status_code == 200
    unset = client.post("/management/v1/project/acme/policy/describe")
    assert (unset.status_code, unset.json()) == (200, {"kind": "project", "id": "acme", "set": False})


def test_the_policy_doors_of_a_project_with_no_record_answer_not_found(client: TestClient) -> None:
    """A policy kept for it would govern a project made later under the id."""
    answers = [client.post(f"/management/v1/project/ghost/policy/{door}", json={"retention_days": 90}) for door in ("set", "describe", "delete")]

    assert [(answer.status_code, answer.json()["code"]) for answer in answers] == [(404, 1)] * 3


def test_project_policy_rejects_a_malformed_project_id(client: TestClient) -> None:
    resp = client.post("/management/v1/project/Bad_Name/policy/set", json={"retention_days": 90})

    assert (resp.status_code, resp.json()["code"]) == (400, 13), resp.text
    assert "invalid project id 'Bad_Name'" in resp.json()["detail"], resp.text


def _list_policies_for(client: TestClient, project: str) -> dict[str, Any]:
    resp = client.get(f"/management/v1/projects/{project}/policies")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, dict)
    return body


def test_project_policies_list_scopes_to_the_projects_own_buckets(client: TestClient, catalog_database: PostgresDatabase) -> None:
    """Another project's policy is not even read from the database, so a listing costs what the project itself holds.

    The table was renamed after its policy was set, and is listed under the name it has now.
    """
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "bucket": "acme-wh", "project": "acme", "status": "active"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-z", "bucket": "other-wh", "project": "other", "status": "active"})
    renamed, location = str(uuid4()), f"s3://acme-wh/{uuid4()}"
    seeding.put_table(catalog_database.url, renamed, name="wh-a$db$u", location=location)
    seeding.put_policy(catalog_database.url, {"kind": "table", "id": "wh-a$db$t", "uuid": renamed, "location": location, "retention_days": 7})
    seeding.put_policy(catalog_database.url, {"kind": "table", "id": "wh-z$rival$t", "uuid": str(uuid4()), "retention_days": 1})

    with statements_naming("rask.maintenance_policies") as ran:
        body = _list_policies_for(client, "acme")
    assert [p["id"] for p in body["policies"]] == ["wh-a$db$u"]
    assert (body["buckets"], body["warehouses"]) == (["acme-wh"], ["wh-a"])
    assert [statement.rows for statement in ran] == [1]


def test_project_policies_list_finds_a_namespace_policy_by_its_warehouse(client: TestClient, catalog_database: PostgresDatabase) -> None:
    """A namespace's policy names no bucket, so only the warehouse its name begins with tells whose it is."""
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "bucket": "acme-wh", "project": "acme", "status": "active"})
    seeding.put_policy(catalog_database.url, {"kind": "namespace", "id": "wh-a$served", "uuid": str(uuid4()), "retention_days": 30})

    body = _list_policies_for(client, "acme")
    assert [p["id"] for p in body["policies"]] == ["wh-a$served"]
    assert body["warehouses"] == ["wh-a"]


def test_project_policies_list_includes_a_deactivated_warehouses_bucket(client: TestClient, catalog_database: PostgresDatabase) -> None:
    """The data of a deactivated warehouse is still the project's, and so is the policy that governs it."""
    seeding.put_warehouse(catalog_database.url, {"id": "wh-old", "bucket": "acme-old", "project": "acme", "status": "deactivated"})
    table_uuid, location = str(uuid4()), f"s3://acme-old/{uuid4()}"
    seeding.put_table(catalog_database.url, table_uuid, name="wh-old$arch$t", location=location)
    seeding.put_policy(catalog_database.url, {"kind": "table", "id": "wh-old$arch$t", "uuid": table_uuid, "location": location, "compact_enabled": False})

    body = _list_policies_for(client, "acme")
    assert [p["id"] for p in body["policies"]] == ["wh-old$arch$t"]
    assert body["buckets"] == ["acme-old"]


def test_project_policies_list_returns_only_its_own_project_record(client: TestClient, catalog_database: PostgresDatabase) -> None:
    """The other project's policy names acme's bucket too, which no door would let it do, so a listing that went by
    buckets would show it."""
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "bucket": "acme-wh", "project": "acme", "status": "active"})
    seeding.put_policy(catalog_database.url, {"kind": "project", "id": "acme", "buckets": ["acme-wh"], "retention_days": 90})
    seeding.put_policy(catalog_database.url, {"kind": "project", "id": "other", "buckets": ["acme-wh"], "retention_days": 1})

    body = _list_policies_for(client, "acme")
    assert [(p["kind"], p["id"]) for p in body["policies"]] == [("project", "acme")]


def test_access_list_is_unsupported_without_fga(client: TestClient) -> None:
    """An empty list would say that nobody has access, when in fact everybody has."""
    resp = client.post("/management/v1/table/lance_catalog$db1$users/access/list")
    assert resp.status_code == 406


def test_maintenance_policy_rejects_an_empty_policy(client: TestClient, fake_ns: MagicMock, claim_described: Callable[[str], str]) -> None:
    fake_ns.describe_table.return_value = DescribeTableResponse(location="s3://lance-test-root/u1_db1$users")
    users = claim_described("lance_catalog$db1$users")
    resp = client.post("/management/v1/table/lance_catalog$db1$users/policy/set", json={})
    assert resp.status_code == 400
    unset = client.post("/management/v1/table/lance_catalog$db1$users/policy/describe")
    assert (unset.status_code, unset.json()["uuid"], unset.json()["set"]) == (200, users, False), "a refused set wrote a policy"
    # `true` is also the default, but a policy that says so is not empty: it overrides a namespace that turned it off.
    resp = client.post("/management/v1/table/lance_catalog$db1$users/policy/set", json={"compact_enabled": True})
    assert resp.status_code == 200, resp.text
