"""`POST /management/v1/table/{id}/changes` refuses a window Lance's row versions do not describe.

Lance records them only on a table with stable row ids. On any other, both version columns read 1 for every row, so a
window over a real append would be empty, which a consumer cannot tell from "nothing changed". The tests get such a table
past the register door by registering an empty location and writing there afterwards.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import httpx2
import lance
import pyarrow as pa
import pyarrow.ipc
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "lance-catalog"
    path.mkdir()
    return path


@pytest.fixture
def catalog(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The catalog, rooted on a local directory."""
    from catalog.core.config import get_settings

    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"file://{root}",
        "LANCE_CONTROL_ROOT": f"file://{tmp_path / 'control'}",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_S3_ACCESS_KEY_ID": "x",
        "LANCE_S3_SECRET_ACCESS_KEY": "x",
        "LANCE_S3_ENDPOINT_URL": "http://127.0.0.1:9",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()

    from catalog.main import app

    with TestClient(app) as client:
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        yield client
    get_settings.cache_clear()


def _rows(ids: list[int]) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64())})


def _valued(ids: list[int]) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "v": pa.array([10 * i for i in ids], pa.int64())})


@pytest.mark.parametrize("kind", ["inserted", "deleted"])
def test_a_table_without_stable_row_ids_is_refused_rather_than_answered_empty(catalog: TestClient, root: Path, kind: str) -> None:
    """Inserted and updated rows are read by a scan, deleted ones from Lance's own record of them."""
    assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
    lance.write_dataset(_rows([1, 2]), str(root / "t"), data_storage_version="2.2")
    lance.write_dataset(_rows([3]), str(root / "t"), mode="append")
    lance.dataset(str(root / "t")).delete("id = 1")

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 1, "end_version": 3, "kind": kind})

    assert resp.status_code == 409, f"{resp.status_code}: {resp.text[:300]}"
    assert resp.json()["code"] == 19, "the spec's InvalidTableState code, which a generated client dispatches on"
    assert "stable row ids" in resp.json()["detail"]


def _governed(catalog: TestClient, root: Path) -> str:
    """`lance_catalog$db$t` at version 1 holding ids 1-3, with stable row ids."""
    uri = str(root / "t")
    lance.write_dataset(_valued([1, 2, 3]), uri, data_storage_version="2.2", enable_stable_row_ids=True)
    assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
    return uri


def _ids(resp: httpx2.Response, uri: str) -> list[int]:
    """The ids a feed answer names. A deleted feed carries only `_rowid`, which is resolved at version 1."""
    assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:300]}"
    answered = pyarrow.ipc.open_file(pa.py_buffer(resp.content)).read_all()
    if "id" in answered.column_names:
        return sorted(answered.column("id").to_pylist())
    if answered.num_rows == 0:
        return []
    at_create = lance.dataset(uri, version=1).to_table(columns=["id"], with_row_id=True)
    id_of = dict(zip(at_create.column("_rowid").to_pylist(), at_create.column("id").to_pylist(), strict=True))
    return sorted(id_of[rowid] for rowid in answered.column("_rowid").to_pylist())


def test_a_closed_window_answers_the_same_set_after_the_table_moves_on(catalog: TestClient, root: Path) -> None:
    """A row updated inside the window and again after it still belongs to the window it changed in."""
    uri = _governed(catalog, root)
    lance.dataset(uri).update({"v": "v + 1"}, where="id = 1")  # v2, inside the window
    lance.dataset(uri).update({"v": "v + 1"}, where="id = 1")  # v3, the same row after it
    lance.dataset(uri).insert(_valued([4]))  # v4

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 1, "end_version": 2, "kind": "updated"})

    assert _ids(resp, uri) == [1], "the window was answered from the latest snapshot, where row 1 last changed at version 3"


def _restore(uri: str) -> None:
    lance.dataset(uri, version=1).restore()


def _overwrite(uri: str) -> None:
    lance.write_dataset(_valued([7]), uri, mode="overwrite")


def _update_columns(uri: str) -> None:
    """Rewrite `v` in place for one row, with `fragment.update_columns` and `LanceOperation.Update`."""
    dataset = lance.dataset(uri)
    updated, fields_modified = dataset.get_fragments()[0].update_columns(pa.table({"_rowid": pa.array([0], pa.uint64()), "v": pa.array([99], pa.int64())}))
    lance.LanceDataset.commit(uri, lance.LanceOperation.Update(updated_fragments=[updated], fields_modified=fields_modified), read_version=dataset.version)


def _dataset_update(uri: str) -> None:
    lance.dataset(uri).update({"v": "v + 1"}, where="id = 1")


def _merge_insert(uri: str) -> None:
    lance.dataset(uri).merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(_valued([2, 9]))


def _compaction(uri: str) -> None:
    lance.dataset(uri).delete("id = 3")
    lance.dataset(uri).optimize.compact_files(target_rows_per_fragment=1024)


def _branch_from_v1(uri: str) -> None:
    """A branch off version 2 that inserts and deletes; the window (1, head] on it starts below its branch point."""
    lance.dataset(uri).insert(_valued([4]))
    lance.dataset(uri).create_branch("dev", 2)
    lance.dataset(uri).checkout_version(("dev", None)).insert(_valued([5]))
    lance.dataset(uri).checkout_version(("dev", None)).delete("id = 2")


def _cleaned(uri: str) -> None:
    """Five versions with a delete at v4, then a cleanup that keeps only v4 and v5, as maintenance does."""
    lance.dataset(uri).insert(_valued([4]))
    lance.dataset(uri).insert(_valued([5]))
    lance.dataset(uri).delete("id = 2")
    lance.dataset(uri).insert(_valued([6]))
    lance.dataset(uri).cleanup_old_versions(retain_versions=2)


@pytest.mark.parametrize(
    ("change", "begin", "kind", "branch", "answer"),
    [
        pytest.param(_restore, 1, "updated", None, 409, id="restore"),
        pytest.param(_overwrite, 1, "inserted", None, 409, id="overwrite"),
        pytest.param(_update_columns, 1, "updated", None, 409, id="update_columns"),
        pytest.param(_dataset_update, 1, "updated", None, [1], id="dataset.update"),
        pytest.param(_merge_insert, 1, "updated", None, [2], id="merge_insert"),
        pytest.param(_compaction, 1, "deleted", None, [3], id="compaction"),
        pytest.param(_branch_from_v1, 1, "deleted", "dev", [2], id="branch-from-v1"),
        pytest.param(_cleaned, 0, "deleted", None, [], id="cleaned-resync-from-0"),
        pytest.param(_cleaned, 3, "deleted", None, 409, id="cleaned-begin-deleted"),
        pytest.param(_cleaned, 3, "updated", None, 409, id="cleaned-begin-updated"),
    ],
)
def test_a_window_is_answered_only_where_the_version_columns_describe_it(
    catalog: TestClient, root: Path, change: Callable[[str], None], begin: int, kind: str, branch: str | None, answer: int | list[int]
) -> None:
    """Restore, Overwrite and an in-place column rewrite are refused, and so is a window whose first manifest is gone.

    An in-place rewrite leaves `_row_last_updated_at_version` as it was, so its window would be empty for a real change.
    `read_transaction` panics on a branch's first manifest, so a window starting below the branch point must not read it.
    """
    uri = _governed(catalog, root)
    change(uri)

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": begin, "kind": kind, "branch": branch})

    if isinstance(answer, int):
        assert resp.status_code == answer, f"{resp.status_code}: {resp.text[:300]}"
        assert resp.json()["code"] == 19 and "begin_version=0" in resp.json()["detail"], resp.json()
    else:
        assert _ids(resp, uri) == answer


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"begin_version": -1}, id="begins-before-version-0"),
        pytest.param({"begin_version": 2, "end_version": 1}, id="ends-before-it-begins"),
        pytest.param({"begin_version": 0, "columns": ["not_a_column"]}, id="names-a-column-the-table-does-not-have"),
    ],
)
def test_a_request_the_feed_cannot_answer_is_refused_as_the_callers_mistake(catalog: TestClient, root: Path, asked: dict[str, object]) -> None:
    """A malformed window answered with no rows would read as "nothing changed".

    Lance refuses an unknown column only once a batch is pulled. After the answer began, that is a 200 whose Arrow file
    does not open.
    """
    _governed(catalog, root)

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"kind": "inserted", **asked})

    assert resp.status_code == 400, f"{resp.status_code}: {resp.text[:300]}"
    assert resp.json()["code"] == 13


@pytest.mark.parametrize(
    ("columns", "answered"),
    [
        pytest.param(None, ["id", "v", "_row_created_at_version", "_row_last_updated_at_version", "_rowid"], id="every-column"),
        pytest.param(["id"], ["id", "_row_created_at_version", "_row_last_updated_at_version", "_rowid"], id="the-callers-columns"),
        pytest.param(["_rowid", "id"], ["_rowid", "id", "_row_created_at_version", "_row_last_updated_at_version"], id="a-version-column-named-once"),
    ],
)
def test_every_answer_carries_the_version_columns_a_consumer_advances_by(
    catalog: TestClient, root: Path, columns: list[str] | None, answered: list[str]
) -> None:
    """A consumer's next request starts at the version it has read to, so it needs one with every row.

    Lance answers the version columns only when they are named, and refuses a name given twice.
    """
    _governed(catalog, root)

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 0, "kind": "inserted", "columns": columns})

    assert resp.status_code == 200, resp.text
    assert pyarrow.ipc.open_file(pa.py_buffer(resp.content)).schema.names == answered


def test_the_feed_of_a_table_of_large_values_reads_few_rows_at_a_time(catalog: TestClient, root: Path) -> None:
    """The catalog holds each record batch of the answer whole. Two rows of 3 MB fit the bytes it reads at a time."""
    large = pa.table({"id": pa.array(range(4), pa.int64()), "film": pa.array([b"f" * 3_000_000] * 4, pa.large_binary())})
    lance.write_dataset(large, str(root / "t"), data_storage_version="2.2", enable_stable_row_ids=True)
    assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200

    resp = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 0, "kind": "inserted"})

    assert resp.status_code == 200, resp.text[:300]
    answer = pyarrow.ipc.open_file(pa.py_buffer(resp.content))
    assert [answer.get_batch(position).num_rows for position in range(answer.num_record_batches)] == [2, 2]


def test_a_window_wider_than_the_feed_reads_in_one_request_is_refused_naming_the_next_window(
    catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feed reads one transaction per version of the window, so an unbounded one would let any reader cause a store read
    for every version a table ever had. A consumer starting from version 0 follows the named windows in steps.
    """

    from catalog.services.tables import reads

    monkeypatch.setattr(reads, "MOST_VERSIONS_IN_A_CHANGE_WINDOW", 2)
    uri = _governed(catalog, root)
    for added in (4, 5, 6):
        lance.dataset(uri).insert(_valued([added]))

    wide = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 1, "kind": "inserted"})
    fits = catalog.post("/management/v1/table/lance_catalog$db$t/changes", json={"begin_version": 1, "end_version": 3, "kind": "inserted"})

    assert (wide.status_code, wide.json().get("code")) == (400, 13), wide.text
    assert "end_version=3" in wide.json()["detail"], wide.text
    assert _ids(fits, uri) == [4, 5]
