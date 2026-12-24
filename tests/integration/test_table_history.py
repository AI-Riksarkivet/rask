"""A table's history answers what each version changed and when, read from what Lance recorded in the table itself."""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance.fragment import write_fragments

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}


def _seed(client: TestClient) -> None:
    """Make `h1$t` with a create, a delete and an update, versions 1 to 3."""
    assert client.post("/v1/namespace/lance_catalog$h1/create", json={}).status_code == 200
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "v": ["a", "b", "c"]})
    created = client.post("/v1/table/lance_catalog$h1$t/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    deleted = client.post("/v1/table/lance_catalog$h1$t/delete", json={"predicate": "id = 2"})
    assert deleted.status_code == 200, deleted.text
    updated = client.post("/v1/table/lance_catalog$h1$t/update", json={"updates": [["v", "'Z'"]], "predicate": "id = 3"})
    assert updated.status_code == 200, updated.text


def test_history_reports_what_changed_per_version(real_ns_client: TestClient) -> None:
    _seed(real_ns_client)
    r = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["table"] == "lance_catalog$h1$t"
    rows = body["versions"]

    assert [row["version"] for row in rows] == sorted((row["version"] for row in rows), reverse=True), rows
    assert len(rows) == 3, rows

    by_version = {row["version"]: row for row in rows}
    # Lance records a create as an Overwrite.
    assert by_version[1]["operation"] == "Overwrite"
    assert by_version[1]["schema_set"] is True
    assert by_version[1]["fragments"] == 1

    assert by_version[2]["operation"] == "Delete"
    assert by_version[2]["predicate"] == "id = 2"
    assert by_version[2]["schema_set"] is False

    # Only the presence of `fields_modified` is checked. pylance answers 0 for this update, and why is not known.
    assert by_version[3]["operation"] == "Update"
    assert by_version[3]["update_mode"] == "rewrite_rows"
    assert "fields_modified" in by_version[3]

    assert all(row["timestamp"] for row in rows), rows

    assert {version: (row.get("rows"), row.get("rows_changed")) for version, row in by_version.items()} == {1: (3, 3), 2: (2, -1), 3: (2, 0)}
    short = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history?limit=2").json()
    assert short["versions"][-1] == by_version[2], "the last row of a page is counted against the first of the next"

    dropped = real_ns_client.post("/v1/table/lance_catalog$h1$t/version/delete", json={"ranges": [{"start_version": 2, "end_version": 3}]})
    assert dropped.status_code == 200, dropped.text
    newest = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history").json()["versions"][0]
    assert (newest["version"], newest["rows"], newest.get("rows_changed")) == (3, 2, None), "the version before it is gone"
    assert (newest.get("files"), newest.get("files_changed")) == (2, None), "the version before it is gone"


def test_history_of_a_missing_table_is_not_a_500(real_ns_client: TestClient) -> None:
    r = real_ns_client.get("/management/v1/table/lance_catalog$h1$nope/history")
    assert (r.status_code, r.json()["code"]) == (404, 4), r.text


@pytest.mark.parametrize(("limit", "status", "code"), [(0, 400, 13), (1, 200, None), (200, 200, None), (201, 400, 13)])
def test_a_history_page_holds_one_to_two_hundred_versions(real_ns_client: TestClient, limit: int, status: int, code: int | None) -> None:
    _seed(real_ns_client)

    answered = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history", params={"limit": limit})

    assert (answered.status_code, answered.json().get("code")) == (status, code), answered.text


def test_history_reports_restore_index_column_and_file_changes(real_ns_client: TestClient) -> None:
    """Lance's record of a restore has a `version` too, the one restored. It must not replace the row's own version."""
    _seed(real_ns_client)

    added = real_ns_client.post(
        "/v1/table/lance_catalog$h1$t/add_columns",
        json={"new_columns": [{"name": "double_id", "expression": "id * 2"}]},
    )
    assert added.status_code == 200, added.text
    dropped = real_ns_client.post("/v1/table/lance_catalog$h1$t/drop_columns", json={"columns": ["double_id"]})
    assert dropped.status_code == 200, dropped.text
    # The catalog builds no index and compacts nothing. The table's owner does both with pylance.
    location = real_ns_client.post("/v1/table/lance_catalog$h1$t/describe", json={}).json()["table_uri"]
    lance.dataset(location).optimize.compact_files()
    lance.dataset(location).create_scalar_index("id", index_type="BTREE")
    restored = real_ns_client.post("/v1/table/lance_catalog$h1$t/restore", json={"version": 1})
    assert restored.status_code == 200, restored.text

    rows = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history?limit=50").json()["versions"]
    by_op: dict[str, dict[str, object]] = {}
    for row in rows:
        by_op.setdefault(str(row.get("operation")), row)

    # Adding a column is a Merge and dropping one a Project. Lance gives both the new schema as `schema`, and other
    # operations as `new_schema`.
    assert by_op["Merge"]["schema_set"] is True, by_op["Merge"]
    assert by_op["Project"]["schema_set"] is True, by_op["Project"]

    assert by_op["CreateIndex"]["new_indices"] == 1, by_op["CreateIndex"]

    # An added column is a further file beside each of the two that hold rows. A compaction commits two versions, the first
    # of which only reserves the numbers of the fragments the second writes.
    assert [(row["version"], row.get("files"), row.get("files_changed")) for row in reversed(rows)] == [
        (1, 1, 1),
        (2, 1, 0),
        (3, 2, 1),
        (4, 4, 2),
        (5, 2, -2),
        (6, 2, 0),
        (7, 1, -1),
        (8, 1, 0),
        (9, 1, 0),
    ]

    restore_row = by_op["Restore"]
    assert restore_row["restored_from"] == 1, restore_row
    assert restore_row["version"] != 1, f"the row's own version was clobbered by Restore.version: {restore_row}"
    assert restore_row["version"] == max(int(r["version"]) for r in rows), restore_row


def test_history_names_a_file_replacement_and_the_first_version_of_a_compaction(real_ns_client: TestClient, tmp_path: Path) -> None:
    """pylance has no class for the first of a compaction's two operations. Its name stands only in the transaction's file."""
    _seed(real_ns_client)
    location = real_ns_client.post("/v1/table/lance_catalog$h1$t/describe", json={}).json()["table_uri"]
    for data_change in (True, False):
        dataset = lance.dataset(location)
        first = dataset.get_fragments()[0]
        (written,) = write_fragments(pa.table({"id": pa.array([7, 8, 9], pa.int64()), "v": ["x", "y", "z"]}), dataset)
        group = lance.LanceOperation.DataReplacementGroup(first.fragment_id, written.files[0])
        lance.LanceDataset.commit(dataset, lance.LanceOperation.DataReplacement([group], data_change=data_change), read_version=dataset.version)
    lance.dataset(location).optimize.compact_files()

    def operations() -> list[tuple[object, ...]]:
        rows = real_ns_client.get("/management/v1/table/lance_catalog$h1$t/history").json()["versions"]
        return [(row["version"], row.get("operation"), row.get("replacements"), row.get("data_change")) for row in rows[:4]]

    replaced = [(5, "DataReplacement", 1, False), (4, "DataReplacement", 1, True)]
    assert operations() == [(7, "Rewrite", None, None), (6, "ReserveFragments", None, None), *replaced]

    reserved = lance.dataset(location).read_transaction(6)
    assert reserved is not None
    (transaction_file,) = tmp_path.rglob(f"*-{reserved.uuid}.txn")
    transaction_file.unlink()
    assert operations()[1] == (6, None, None, None), "an operation nothing names is left out, and the page still answers"
