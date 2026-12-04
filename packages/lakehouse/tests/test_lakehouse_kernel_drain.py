"""One primitive under every control-root record registry (SKG-08): each record's key is the one ``record_key`` derives,
and a stored record no reader can parse is refused, never read as absent.
"""

from pathlib import Path

import pytest

from lakehouse.records.record_store import read_record
from lakehouse.storage.options import StorageOptions


# --------------------------------------------------------------------------------------------------
# SKG-08 — one registry primitive, and the drift the four copies produced
# --------------------------------------------------------------------------------------------------


def test_the_record_key_shape_is_unchanged_by_the_de_duplication() -> None:
    """A golden key: records already on the control root must stay addressable, so the derivation of a record's key from
    its prefix, kind and key is the one ``record_key``."""
    from lakehouse.records.record_store import record_key

    assert record_key("_trash", "table", "db$t") == "_trash/table-f74c29b36c7f71a511912ddc.json"


def test_a_record_whose_body_is_json_null_is_refused_and_never_read_as_absent(tmp_path: Path) -> None:
    """A stored record that parses as JSON and is no object decides nothing a reader may act on: absent would let a door
    proceed as though nothing were recorded."""
    (tmp_path / "_records").mkdir()
    (tmp_path / "_records" / "x.json").write_text("null")

    with pytest.raises(ValueError, match="not a JSON object"):
        read_record(str(tmp_path), StorageOptions(), "_records/x.json")
