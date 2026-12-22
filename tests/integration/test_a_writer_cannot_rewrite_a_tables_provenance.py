"""A writer cannot set or remove what the catalog itself records on a table: its uuid, its lineage id and its primary key.

Each door here is one any writer may use. The table is read back from disk every time, because a refusal that still
committed the change would be the worst answer.
"""

import json
from typing import Any, Final

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
PK = {"lance-schema:unenforced-primary-key": "true"}
DECLARED: Final = frozendict({b"lineage.dataset_id": b"m$t"})
FORGED_UUID = "00000000-0000-4000-8000-000000000000"

#: One key field is nested, so its parent must be guarded too. It is marked with `on`, which Lance also reads as "part of
#: the key" (pylance 13).
SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False, metadata=PK),
        pa.field("payload", pa.string()),
        pa.field("st", pa.struct([pa.field("k", pa.int64(), nullable=False, metadata={"lance-schema:unenforced-primary-key": "on"})]), nullable=False),
    ]
)


def _rows(metadata: dict[bytes, bytes] | None = None) -> pa.Table:
    table = pa.table(
        {"id": [1, 2], "payload": ["a", "b"], "st": [{"k": 1}, {"k": 2}]},
        schema=SCHEMA,
    )
    return table.replace_schema_metadata(metadata) if metadata else table


@pytest.fixture
def tier(real_ns_client: TestClient) -> tuple[TestClient, str]:
    """`m$t` made through the catalog, with a `lineage.dataset_id` written by pylance, since no door takes one."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$m/create", json={}).status_code == 200
    created = real_ns_client.post("/v1/table/lance_catalog$m$t/create?mode=create", content=encode_arrow_stream(_rows()), headers=ARROW)
    assert created.status_code == 200, created.text
    location = str(created.json()["location"])
    lance.dataset(location).update_schema_metadata({k.decode(): v.decode() for k, v in DECLARED.items()})
    return real_ns_client, location


#: The door and the body of each write that must be refused. A `create` case makes a new table.
CASES: dict[str, tuple[str, Any]] = {
    "set lineage.* on the native route": ("/v1/table/lance_catalog$m$t/schema_metadata/update", {"lineage.dataset_id": "lance_catalog$victim$payroll"}),
    "null lineage.* on the dataplane route": ("/v1/table/lance_catalog$m$t/schema_metadata/update", {"lineage.dataset_id": None}),
    "set rask.* through the spec envelope": (
        "/v1/table/lance_catalog$m$t/schema_metadata/update",
        {"id": ["m", "t"], "metadata": {"rask.blob.external_base": "s3://other/"}},
    ),
    "lineage.* in a create payload": ("create", _rows({b"lineage.dataset_id": b"victim$payroll"})),
    "rask.* in a create payload": ("create", _rows({b"rask.blob.external_base": b"s3://other/"})),
    "lineage.* in create properties": ("create?properties=" + json.dumps({"lineage.dataset_id": "lance_catalog$victim$payroll"}), _rows()),
    # The catalog gives a table its uuid and answers it as `rask.uuid`. No door takes one from a caller.
    "rask.* in declare properties": ("/v1/table/lance_catalog$m$u/declare", {"properties": {UUID_PROPERTY: FORGED_UUID}}),
    "rask.* in register properties": ("/v1/table/lance_catalog$m$u/register", {"location": "elsewhere", "properties": {UUID_PROPERTY: FORGED_UUID}}),
    "lineage.* in an insert overwrite payload": ("/v1/table/lance_catalog$m$t/insert?mode=overwrite", _rows({b"lineage.dataset_id": b"victim$payroll"})),
    # A create that overwrites a table makes a new version of it, so the key must stay.
    "a create overwrite without the primary key": ("/v1/table/lance_catalog$m$t/create?mode=overwrite", _rows().drop_columns(["id"])),
    "drop the primary key": ("/v1/table/lance_catalog$m$t/drop_columns", {"columns": ["id"]}),
    "drop a struct holding a key field": ("/v1/table/lance_catalog$m$t/drop_columns", {"columns": ["st"]}),
    "drop a nested key field": ("/v1/table/lance_catalog$m$t/drop_columns", {"columns": ["st.k"]}),
    "rename the primary key": ("/v1/table/lance_catalog$m$t/alter_columns", {"alterations": [{"path": "id", "rename": "id2"}]}),
    "rename a struct holding a key field": ("/v1/table/lance_catalog$m$t/alter_columns", {"alterations": [{"path": "st", "rename": "st2"}]}),
    "re-type the primary key to its own type": ("/v1/table/lance_catalog$m$t/alter_columns", {"alterations": [{"path": "id", "data_type": {"type": "int64"}}]}),
    "re-type a nested key field": ("/v1/table/lance_catalog$m$t/alter_columns", {"alterations": [{"path": "st.k", "data_type": {"type": "int64"}}]}),
    "make the primary key nullable": ("/v1/table/lance_catalog$m$t/alter_columns", {"alterations": [{"path": "id", "nullable": True}]}),
}


@pytest.mark.parametrize("case", list(CASES))
def test_a_writer_cannot_rewrite_a_tables_provenance(tier: tuple[TestClient, str], case: str) -> None:
    client, location = tier
    door, body = CASES[case]
    before = lance.dataset(location)

    if door.startswith("create"):
        response = client.post(f"/v1/table/lance_catalog$m$u/{door}", content=encode_arrow_stream(body), headers=ARROW)
    elif isinstance(body, pa.Table):
        response = client.post(door, content=encode_arrow_stream(body), headers=ARROW)
    else:
        response = client.post(door, json=body)

    assert response.status_code == 400, f"{case}: {response.status_code} {response.text}"
    assert response.json()["code"] == 13, response.json()  # INVALID_INPUT
    after = lance.dataset(location)
    assert after.version == before.version, f"{case}: refused, but the table still moved to v{after.version}"
    assert after.schema.equals(before.schema, check_metadata=True), f"{case}: refused, but the schema changed"
    assert client.post("/v1/table/lance_catalog$m$u/exists", json={}).status_code == 404, f"{case}: a refused create still landed a table"


def _ref(location: str, branch: str | None) -> lance.LanceDataset:
    dataset = lance.dataset(location)
    return dataset.checkout_version((branch, None)) if branch else dataset


@pytest.mark.parametrize(
    ("door", "branch", "loose"),
    [
        pytest.param("insert", None, False, id="insert-main-exact-types"),
        pytest.param("insert", None, True, id="insert-main-cast"),
        pytest.param("insert", "work", False, id="insert-branch-exact-types"),
        pytest.param("insert", "work", True, id="insert-branch-cast"),
        pytest.param("create", None, False, id="create-main"),
    ],
)
def test_an_overwrite_keeps_the_tables_provenance(tier: tuple[TestClient, str], door: str, branch: str | None, loose: bool) -> None:
    """Lance takes the schema of an overwrite from its rows, so rows that carry no metadata would erase the lineage id and
    the key. `loose` rows are not in the table's types, as from a browser, which sends every number as float64."""
    client, location = tier
    query = "mode=overwrite"
    if branch:
        assert client.post("/v1/table/lance_catalog$m$t/branches/create", json={"name": branch}).status_code == 200
        query += f"&branch={branch}"
    payload = pa.Table.from_arrays(_rows().columns, schema=pa.schema([f.remove_metadata() for f in SCHEMA]))
    if loose:
        payload = payload.set_column(0, pa.field("id", pa.float64(), nullable=False), pa.array([1.0, 2.0]))
    before = _ref(location, branch).schema

    response = client.post(f"/v1/table/lance_catalog$m$t/{door}?{query}", content=encode_arrow_stream(payload), headers=ARROW)

    assert response.status_code == 200, response.text
    after = _ref(location, branch)
    assert after.count_rows() == 2
    assert after.schema.equals(before, check_metadata=True), (
        f"the overwrite rewrote the table's provenance: {after.schema.metadata} {after.schema.field('id').metadata}"
    )
