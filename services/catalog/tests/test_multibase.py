"""#3-B — Lance multi-base DATA distribution.

The write path (`tables.creation._write_blob`) is the only place multi-base touches Lance, so it is driven on real
pylance over local directories and the manifest it commits is read back: the bases it registers, where each data file
landed, and that the #5a invariant (2.2 + stable row ids) survives multi-base. Config allowlist parsing mirrors the
external-blob-bases property.
"""

from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from lance_namespace import InvalidInputError

from catalog.services.tables import creation
from lakehouse.storage.options import StorageOptions


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2], pa.int64())})


#: One row past Lance's default rows per file, so a write makes two data files and round-robins them across two bases.
_TWO_FILES = 1024 * 1024 + 1


def _registered(dataset: lance.LanceDataset) -> dict[str, int]:
    """Each base ``dataset``'s manifest registers, its path to its id."""
    return {base.path: base_id for base_id, base in dataset.base_paths().items()}


def _bases_holding_data(dataset: lance.LanceDataset) -> list[int | None]:
    """The base id of each data file of ``dataset``, in fragment order; ``None`` is the table's root."""
    return [data_file.base_id for fragment in dataset.get_fragments() for data_file in fragment.data_files()]


def test_a_create_registers_its_bases_and_writes_its_data_only_to_its_own_directories_and_an_overwrite_keeps_them(tmp_path: Path) -> None:
    """[[LH-252]] Each approved data base registers the TABLE'S OWN directory beneath it, never the approved base, and
    the fragments round-robin across those directories; an external blob base is registered and written to never. An
    overwrite that re-supplies the bases registers nothing new and still writes to them, rather than concentrating its
    fragments in the root (audit F1). The table stays at file format 2.2 with stable row ids (#5a)."""
    location = str(tmp_path / "tbl")
    media = str(tmp_path / "media")
    approved = [str(tmp_path / "b1"), str(tmp_path / "b2" / "data")]
    rows = pa.table({"id": pa.array(range(_TWO_FILES), pa.int64())})

    creation._write_blob(rows, location, StorageOptions(), mode="create", external_blob_bases=[media], data_bases=creation.table_data_bases(approved, "t-1"))

    created = lance.dataset(location)
    registered = _registered(created)
    assert set(registered) == {media, f"{approved[0]}/t-1", f"{approved[1]}/t-1"}
    data_ids = [registered[f"{approved[0]}/t-1"], registered[f"{approved[1]}/t-1"]]
    assert _bases_holding_data(created) == data_ids, "the fragments were not round-robined across the table's own directories"
    assert (created.data_storage_version, created.has_stable_row_ids) == ("2.2", True)

    creation._write_blob(
        _table(), location, StorageOptions(), mode="overwrite", external_blob_bases=[], data_bases=creation.registered_data_bases(approved, created)
    )

    overwritten = lance.dataset(location)
    assert _registered(overwritten) == registered, "an overwrite registered a base"
    assert _bases_holding_data(overwritten) == data_ids[:1], "the overwrite's fragment did not land under the re-supplied base"
    assert (overwritten.data_storage_version, overwritten.has_stable_row_ids) == ("2.2", True)


def test_colliding_data_base_names_rejected() -> None:
    # audit F2: two DISTINCT approved URIs that collapse to the same lossy _base_name must be rejected loudly,
    # not silently misroute fragments (one base becomes unaddressable / target resolution ambiguous).
    with pytest.raises(InvalidInputError):
        creation.table_data_bases(["s3://bkt/a/c", "s3://bkt/a-c"], "t-1")  # both → base name "bkt-a-c"


def test_duplicate_data_base_is_deduped() -> None:
    # audit F2: a repeated base must not double-register / double-target the round-robin.
    assert creation.table_data_bases(["s3://b1", "s3://b1"], "t-1") == [creation.DataBase(path="s3://b1/t-1", name="b1")]


def test_the_vend_door_reads_a_real_multibase_manifest_and_decides_on_its_bases(tmp_path: Any) -> None:
    """Real local Lance writes, no mocks: the vend door must decide from the MANIFEST'S declared bases.

    [[LH-057]]. It used to ask "does any fragment carry a `base_id`" and fall back to server-mediated
    for every table that answered yes, which was right while the session policy reached only the
    primary bucket. `build_session_policy` grants each sanctioned base now, so the question is whether
    a base exists that it could NOT grant — and that is answered off the same manifest read the door
    already does for the optimistic-commit version.
    """
    from catalog.core.vending import dataset_facts, unsanctioned_bases

    single = str(tmp_path / "single")
    lance.write_dataset(_table(), single, data_storage_version="2.2")
    facts = dataset_facts(single, StorageOptions())
    assert facts.read_version >= 1 and facts.base_uris == (), f"a single-location table declared bases: {facts.base_uris}"
    assert unsanctioned_bases(single, facts.base_uris) == ()

    mb = str(tmp_path / "mb")
    base = str(tmp_path / "base")
    lance.write_dataset(
        _table(),
        mb,
        initial_bases=[lance.DatasetBasePath(base, is_dataset_root=False, name="b1")],
        target_bases=["b1"],
        data_storage_version="2.2",
    )
    mb_bases = dataset_facts(mb, StorageOptions()).base_uris
    assert mb_bases, "the registered base is absent from the manifest read, so the policy would be scoped to less than the table"

    # Nobody sanctioned it → the door must proxy, exactly as it always did for this shape.
    assert unsanctioned_bases(mb, mb_bases) == mb_bases
    # AND a local path can never be sanctioned, whatever the allowlist says: the session policy is
    # written in S3 ARNs, so a location it cannot address is one a direct client could not reach. The
    # allowlist is not a way to vouch for a spelling the policy cannot express.
    assert unsanctioned_bases(mb, mb_bases, sanctioned_bases=[str(tmp_path)]) == mb_bases
