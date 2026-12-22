"""A table whose data files are spread over several approved bases."""

from functools import partial
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, InvalidInputError, connect

from catalog.core.vending import unsanctioned_bases
from catalog.services.tables import creation
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2], pa.int64())})


#: One row past Lance's default rows per file, so a write makes two data files and round-robins them across two bases.
_TWO_FILES = 1024 * 1024 + 1


def _registered(dataset: lance.LanceDataset) -> dict[str, int]:
    """The id of each base the manifest of `dataset` registers, by path."""
    return {base.path: base_id for base_id, base in dataset.base_paths().items()}


def _bases_holding_data(dataset: lance.LanceDataset) -> list[int | None]:
    """The base id of each data file of `dataset`, in fragment order. `None` is the table's root."""
    return [data_file.base_id for fragment in dataset.get_fragments() for data_file in fragment.data_files()]


def test_a_create_registers_its_bases_and_writes_its_data_only_to_its_own_directories_and_an_overwrite_keeps_them(
    tmp_path: Path, catalog_pool: Database
) -> None:
    """Each approved base registers the table's own directory beneath it, and the fragments take turns across them.

    An external blob base is registered but never written to.
    """
    ns = connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(CreateNamespaceRequest(id=["db"]))
    control = ControlRoot(control_root=str(tmp_path / "control"))
    media = str(tmp_path / "media")
    approved = [str(tmp_path / "b1"), str(tmp_path / "b2" / "data")]
    create = partial(creation.create_table, ns, StorageOptions(), ["db", "t"], root=str(tmp_path / "data"), data_bases=approved, holder="db$t")
    rows = pa.table({"id": pa.array(range(_TWO_FILES), pa.int64())})

    location = create(table=rows, mode="create", external_blob_bases=[media], claims=judged(control, catalog_pool)).response.location

    created = lance.dataset(location)
    registered = _registered(created)
    [own] = {Path(path).name for path in registered if path != media}
    assert set(registered) == {media, f"{approved[0]}/{own}", f"{approved[1]}/{own}"}
    data_ids = [registered[f"{approved[0]}/{own}"], registered[f"{approved[1]}/{own}"]]
    assert _bases_holding_data(created) == data_ids, "the fragments were not round-robined across the table's own directories"
    assert (created.data_storage_version, created.has_stable_row_ids) == ("2.2", True)

    stamp = {"rask.author": "alice", "rask.operation": "overwrite_table"}
    create(table=_table(), mode="overwrite", overwriting=door_table(ns, control, ["db", "t"], database=catalog_pool), transaction_properties=stamp)

    overwritten = lance.dataset(location)
    assert _registered(overwritten) == registered, "an overwrite registered a base"
    assert _bases_holding_data(overwritten) == data_ids[:1], "the overwrite's fragment did not land under the re-supplied base"
    assert (overwritten.data_storage_version, overwritten.has_stable_row_ids) == ("2.2", True)


def test_colliding_data_base_names_rejected() -> None:
    # With two bases under one name, a fragment could land in the wrong one.
    with pytest.raises(InvalidInputError):
        creation.table_data_bases(["s3://bkt/a/c", "s3://bkt/a-c"], "t-1")  # both are named "bkt-a-c"


def test_duplicate_data_base_is_deduped() -> None:
    assert creation.table_data_bases(["s3://b1", "s3://b1"], "t-1") == [creation.DataBase(path="s3://b1/t-1", name="b1")]


def test_a_local_base_is_covered_by_no_vend_whatever_the_allowlist_says() -> None:
    """The policy of a vended session names S3 ARNs, so it cannot grant a local path."""
    assert unsanctioned_bases("/data/tbl", ("/data/base",), sanctioned_bases=("/data",)) == ("/data/base",)
