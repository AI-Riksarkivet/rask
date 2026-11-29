"""One primitive under every control-root record registry (SKG-08): each record's key is the one ``record_key`` derives,
and a stored record no reader can parse is refused as its registry's own unreadable-record error, never read as absent.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from lakehouse.records import control_prefixes, maintenance_policies, project_records, trash, warehouse_records
from lakehouse.records.base_registry import BaseRegistry, UnreadableBaseRecordError, read_base_record, record_key_for
from lakehouse.records.maintenance_policies import UnreadableBucketClaimError
from lakehouse.records.project_records import UnreadableProjectRecordError
from lakehouse.records.record_store import UnreadableRecordError
from lakehouse.records.trash import UnreadableTrashRecordError
from lakehouse.records.warehouse_records import UnreadableWarehouseRecordError
from lakehouse.storage.options import StorageOptions


_TABLE_UUID = "7c0e2f4a-5b1d-4e8f-9a3c-2d6b8e1f0a47"


# --------------------------------------------------------------------------------------------------
# SKG-08 — one registry primitive, and the drift the four copies produced
# --------------------------------------------------------------------------------------------------


def test_the_record_key_shape_is_unchanged_by_the_de_duplication() -> None:
    """A golden key per prefix: records already on the control root must stay addressable.

    A protection record is keyed by its object's uuid (ADR 0173 §8), the trash record by the dropped object's name; the
    derivation from that key is the one ``record_key``.
    """
    from lakehouse.records.record_store import record_key

    assert record_key("_protection", "table", _TABLE_UUID) == "_protection/table-9f9a37202eeb7dc7cabba84b.json"
    assert record_key("_trash", "table", "db$t") == "_trash/table-f74c29b36c7f71a511912ddc.json"


def _a_base_record(root: Path) -> object:
    location = "s3://bucket/t"
    stored = root / record_key_for(location)
    stored.parent.mkdir(parents=True)
    stored.write_text(json.dumps({"entries": "not a list"}))
    return read_base_record(BaseRegistry(control_root=str(root), storage_options=StorageOptions()), location)


def _a_bucket_claim(root: Path) -> object:
    claim = root / control_prefixes.BUCKET_CLAIMS / "b.json"
    claim.parent.mkdir(parents=True)
    claim.write_text(json.dumps({"project": 7}))
    return maintenance_policies.policy_project(str(root), StorageOptions(), "s3://b/t")


def _a_project_record(_root: Path) -> object:
    return project_records.read({"status": 7}, at="_projects/p.json")


def _a_warehouse_record(_root: Path) -> object:
    return warehouse_records.read({"id": "w"}, at="_warehouses/w.json")


def _a_trash_record(_root: Path) -> object:
    return trash.read({"id": 7}, at="_trash/table-x.json")


@pytest.mark.parametrize(
    ("reader", "refusal"),
    [
        pytest.param(_a_base_record, UnreadableBaseRecordError, id="base"),
        pytest.param(_a_bucket_claim, UnreadableBucketClaimError, id="bucket-claim"),
        pytest.param(_a_project_record, UnreadableProjectRecordError, id="project"),
        pytest.param(_a_warehouse_record, UnreadableWarehouseRecordError, id="warehouse"),
        pytest.param(_a_trash_record, UnreadableTrashRecordError, id="trash"),
    ],
)
def test_every_registry_refuses_a_record_it_cannot_read_as_its_own_unreadable_record_error(
    tmp_path: Path, reader: Callable[[Path], object], refusal: type[UnreadableRecordError]
) -> None:
    """One family for a stored record no reader can parse, a ``ValueError`` by its kind: invalid input to the reader."""
    with pytest.raises(UnreadableRecordError) as caught:
        reader(tmp_path)

    assert type(caught.value) is refusal
    assert isinstance(caught.value, ValueError)
