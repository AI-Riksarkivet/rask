"""One primitive under every control-root record registry (SKG-08): each record's key is the one ``record_key`` derives,
and a stored record no reader can parse is refused as its registry's own unreadable-record error, never read as absent.
"""

import json
from pathlib import Path

import pytest

from lakehouse.records.base_registry import BaseRegistry, UnreadableBaseRecordError, read_base_record, record_key_for
from lakehouse.records.record_store import UnreadableRecordError, read_record
from lakehouse.storage.options import StorageOptions


# --------------------------------------------------------------------------------------------------
# SKG-08 — one registry primitive, and the drift the four copies produced
# --------------------------------------------------------------------------------------------------


def test_the_record_key_shape_is_unchanged_by_the_de_duplication() -> None:
    """A golden key: records already on the control root must stay addressable, so the derivation of a record's key from
    its prefix, kind and key is the one ``record_key``."""
    from lakehouse.records.record_store import record_key

    assert record_key("_trash", "table", "db$t") == "_trash/table-f74c29b36c7f71a511912ddc.json"


def _a_base_record(root: Path) -> object:
    location = "s3://bucket/t"
    stored = root / record_key_for(location)
    stored.parent.mkdir(parents=True)
    stored.write_text(json.dumps({"entries": "not a list"}))
    return read_base_record(BaseRegistry(control_root=str(root), storage_options=StorageOptions()), location)


def test_the_base_registry_refuses_a_record_it_cannot_read_as_its_own_unreadable_record_error(tmp_path: Path) -> None:
    """One family for a stored record no reader can parse, a ``ValueError`` by its kind: invalid input to the reader."""
    with pytest.raises(UnreadableRecordError) as caught:
        _a_base_record(tmp_path)

    assert type(caught.value) is UnreadableBaseRecordError
    assert isinstance(caught.value, ValueError)


def test_a_record_whose_body_is_json_null_is_refused_and_never_read_as_absent(tmp_path: Path) -> None:
    """A stored record that parses as JSON and is no object decides nothing a reader may act on: absent would let a door
    proceed as though nothing were recorded."""
    (tmp_path / "_bases").mkdir()
    (tmp_path / "_bases" / "x.json").write_text("null")

    with pytest.raises(ValueError, match="not a JSON object"):
        read_record(str(tmp_path), StorageOptions(), "_bases/x.json")
