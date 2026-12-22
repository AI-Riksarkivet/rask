"""The search for files that no version of a table references leaves some tables out for good.

Such a table is excluded, since no later try can scan it. A scan that failed is a partial answer, which a later one may
complete.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest

from maintenance.services import orphans


def test_a_history_past_the_version_ceiling_is_an_exclusion_not_a_partial_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ceiling bounds what one scan spends on one table's versions."""
    monkeypatch.setattr(orphans, "_MAX_VERSIONS", 2)
    uri = str(tmp_path / "busy.lance")
    lance.write_dataset(pa.table({"id": [1]}), uri)
    for _ in range(2):
        lance.write_dataset(pa.table({"id": [1]}), uri, mode="append")

    scan = orphans.scan_dataset(pafs.LocalFileSystem(), uri, prefix=uri)

    assert (scan.checked, scan.excluded, scan.orphans, scan.reason) == (
        False,
        True,
        [],
        f"{uri}: 3 versions exceed the 2-version ceiling, so its unreferenced files were not looked for",
    )
