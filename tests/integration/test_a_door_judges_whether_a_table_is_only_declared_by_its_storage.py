"""A table is only declared when its own location holds no committed manifest, whatever Lance's `dir` backend answers.

The backend looks in the wrong place for a table registered at a location of several segments and calls it only declared
(pylance 13). A door that believed it would hide the table from listings, or write into it on a create.
"""

import datetime as dt
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import lance
import numpy as np
import pyarrow as pa
import pyarrow.fs as pafs
import pytest
from fastapi.testclient import TestClient
from lance.arrow import bfloat16_array
from lance_namespace import CreateNamespaceRequest, DescribeTableRequest
from pydantic import BaseModel, ConfigDict

from catalog.core.identifiers import with_minted_uuid
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.objectfs import fs_and_base
from tests import served_warehouses
from tests.postgres_server import PostgresDatabase


#: A nested location, relative to its warehouse's root. Its non-ASCII segment is percent-encoded in a describe's answer
#: and not in the store's key.
_NESTED = "db-outside/räksmörgås"


def _every_stored_type() -> pa.Table:
    """One row with a column of every Arrow type and extension pylance 13 stores at file version 2.2.

    Lance refuses `decimal32`, `decimal64`, `interval` and `union`, so they are left out.
    """
    uuids = pa.array([uuid.uuid4().bytes], pa.uuid())
    columns = {
        "null": pa.array([None], pa.null()),
        "bool": pa.array([True]),
        "i8": pa.array([1], pa.int8()),
        "u8": pa.array([1], pa.uint8()),
        "i16": pa.array([1], pa.int16()),
        "u16": pa.array([1], pa.uint16()),
        "i32": pa.array([1], pa.int32()),
        "u32": pa.array([1], pa.uint32()),
        "i64": pa.array([1], pa.int64()),
        "u64": pa.array([1], pa.uint64()),
        "f16": pa.array(np.array([1.0], dtype=np.float16)),
        "f32": pa.array([1.0], pa.float32()),
        "f64": pa.array([1.0], pa.float64()),
        "d128": pa.array([Decimal("1.25")], pa.decimal128(20, 2)),
        "d256": pa.array([Decimal("1.25")], pa.decimal256(40, 2)),
        "date32": pa.array([dt.date(2026, 1, 1)], pa.date32()),
        "date64": pa.array([dt.date(2026, 1, 1)], pa.date64()),
        "time32": pa.array([dt.time(1, 2, 3)], pa.time32("s")),
        "time64": pa.array([dt.time(1, 2, 3)], pa.time64("us")),
        "ts": pa.array([dt.datetime(2026, 1, 1)], pa.timestamp("us")),
        "tstz": pa.array([dt.datetime(2026, 1, 1)], pa.timestamp("us", tz="UTC")),
        "dur": pa.array([dt.timedelta(seconds=1)], pa.duration("s")),
        "utf8": pa.array(["a"]),
        "lutf8": pa.array(["a"], pa.large_string()),
        "bin": pa.array([b"a"]),
        "lbin": pa.array([b"a"], pa.large_binary()),
        "fsb": pa.array([b"ab"], pa.binary(2)),
        "list": pa.array([[1]], pa.list_(pa.int32())),
        "llist": pa.array([[1]], pa.large_list(pa.int32())),
        "fsl": pa.array([[1.0, 2.0]], pa.list_(pa.float32(), 2)),
        "struct": pa.StructArray.from_arrays(
            [pa.array([1], pa.int32()), uuids], fields=[pa.field("a", pa.int32(), metadata={"unit": "m"}), pa.field("u", pa.uuid())]
        ),
        "uuids": pa.LargeListArray.from_arrays(pa.array([0, 1], pa.int64()), uuids),
        "dict": pa.array(["a"]).dictionary_encode(),
        "map": pa.array([[("k", 1)]], pa.map_(pa.string(), pa.int32())),
        "blob": lance.blob_array([b"payload"]),
        "uuid": uuids,
        "tensor": pa.FixedShapeTensorArray.from_numpy_ndarray(np.ones((1, 2, 2), dtype=np.float32)),
        "json": pa.array(['{"a": 1}'], pa.json_()),
        "bool8": pa.array([1], pa.bool8()),
        "opaque": pa.ExtensionArray.from_storage(pa.opaque(pa.binary(), "t", "v"), pa.array([b"x"])),
        "bf16": bfloat16_array([1.0]),
    }
    return pa.table(columns).replace_schema_metadata({"owner": "pipeline"})


class Held(BaseModel):
    """The catalog, and the tables every case asks about."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    #: Each table's location by the name it has after a case. A rename keeps the location.
    locations: dict[str, str]
    #: The backend's detailed describe of the twin, which it gets right, and which `held`'s describe must equal.
    twin_schema: dict[str, Any]


def _ok(client: TestClient, path: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 — the request's own keywords
    answer = client.post(path, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.text}"
    return answer.json()


@pytest.fixture
def held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Held]:
    """A catalog whose namespace `wh-a$db` holds four tables.

    `held` is registered at a nested location, `twin` over the same data at a location of one segment, `decl` is declared,
    and `staged` is declared with a first commit staged and never finalized.
    """
    default_root, registry = tmp_path / "default", tmp_path / "registry"
    for directory in (default_root, registry):
        directory.mkdir()
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(default_root),
        "LANCE_CONTROL_ROOT": f"file://{registry}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        settings = get_settings()
        served = served_warehouses.serve_warehouse(catalog_database.url, settings, {"id": "wh-a", "project": "acme"})
        backend = served_warehouses.catalog_of(settings, served)
        backend.create_namespace(CreateNamespaceRequest(id=["wh-a", "db"], properties=with_minted_uuid(None)))
        store = settings.storage_options()
        for location in (_NESTED, "twin"):
            lance.write_dataset(
                _every_stored_type(),
                f"{served.root_uri}/{location}",
                data_storage_version="2.2",
                enable_stable_row_ids=True,
                storage_options=store.in_clear(),
            )
        _ok(client, "/v1/table/wh-a$db$held/register", json={"location": _NESTED})
        _ok(client, "/v1/table/wh-a$db$twin/register", json={"location": "twin"})
        _ok(client, "/v1/table/wh-a$db$decl/declare", json={})
        staged = _ok(client, "/v1/table/wh-a$db$staged/declare", json={})["location"]
        # A refused commit of a stock client leaves a manifest named by its version and a uuid, which is no version.
        fs, twin = fs_and_base(f"{served.root_uri}/twin", store)
        (written,) = [info.path for info in fs.get_file_info(pafs.FileSelector(f"{twin}/_versions")) if info.path.endswith(".manifest")]
        _fs, staged_base = fs_and_base(staged, store)
        with fs.open_input_stream(written) as source, fs.open_output_stream(f"{staged_base}/_versions/1.manifest-{uuid.uuid4()}") as sink:
            sink.write(source.read())
        twin_described = backend.describe_table(DescribeTableRequest(id=["wh-a", "db", "twin"], load_detailed_metadata=True))
        assert twin_described.var_schema is not None, "precondition: the backend loads the twin's metadata"
        nested = _ok(client, "/v1/table/wh-a$db$held/describe", json={})["location"]
        yield Held(
            client=client,
            locations={"held": nested, "moved": nested, "staged": _ok(client, "/v1/table/wh-a$db$staged/describe", json={})["location"]},
            twin_schema=twin_described.var_schema.model_dump(by_alias=True, exclude_none=True),
        )
    get_settings.cache_clear()


_ROWS = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))


_EXIST_OK = {"params": {"mode": "exist_ok"}, "content": _ROWS, "headers": {"Content-Type": ARROW_STREAM_MEDIA_TYPE}}


@pytest.mark.parametrize(
    ("method", "path", "sent", "status", "answers", "named"),
    [
        pytest.param(
            "GET",
            "/v1/namespace/wh-a$db/table/list",
            {"params": {"include_declared": "false"}},
            200,
            lambda _: {"tables": ["held", "twin"]},
            "held",
            id="list-tables",
        ),
        pytest.param(
            "GET",
            "/v1/table",
            {"params": {"include_declared": "false"}},
            200,
            lambda _: {"tables": ["wh-a$db$held", "wh-a$db$twin"]},
            "held",
            id="list-all-tables",
        ),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$held/describe",
            {"params": {"check_declared": "true"}, "json": {}},
            200,
            lambda _: {"is_only_declared": False},
            "held",
            id="describe",
        ),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$held/describe",
            {"params": {"load_detailed_metadata": "true"}, "json": {}},
            200,
            lambda held: {"is_only_declared": False, "version": 1, "schema": held.twin_schema},
            "held",
            id="describe-detailed",
        ),
        pytest.param("POST", "/v1/table/wh-a$db$held/create", _EXIST_OK, 200, lambda _: {"version": 1}, "held", id="create-exist-ok"),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$held/rename",
            {"json": {"id": ["wh-a", "db", "held"], "new_table_name": "moved"}},
            200,
            lambda _: {},
            "moved",
            id="rename",
        ),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$staged/describe",
            {"params": {"check_declared": "true"}, "json": {}},
            200,
            lambda _: {"is_only_declared": True},
            "staged",
            id="describe-a-declaration",
        ),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$staged/describe",
            {"params": {"load_detailed_metadata": "true"}, "json": {}},
            200,
            lambda _: {"is_only_declared": True, "version": None, "schema": None},
            "staged",
            id="describe-a-declaration-detailed",
        ),
        pytest.param("POST", "/v1/table/wh-a$db$staged/create", _EXIST_OK, 200, lambda _: {"version": 1}, "staged", id="create-exist-ok-into-a-declaration"),
        pytest.param(
            "POST",
            "/v1/table/wh-a$db$staged/rename",
            {"json": {"id": ["wh-a", "db", "staged"], "new_table_name": "moved"}},
            404,
            lambda _: {"code": 4},
            "staged",
            id="rename-a-declaration",
        ),
    ],
)
def test_a_door_answers_a_table_by_its_own_storage(
    held: Held, method: str, path: str, sent: dict[str, Any], status: int, answers: Callable[[Held], dict[str, Any]], named: str
) -> None:
    """The nested table holds a version and the staged one none, and each is still at its location afterwards."""
    answer = held.client.request(method, path, **sent)

    assert answer.status_code == status, answer.text
    expected = answers(held)
    assert {key: answer.json().get(key) for key in expected} == expected
    assert _ok(held.client, f"/v1/table/wh-a$db${named}/describe", json={})["location"] == held.locations[named]
