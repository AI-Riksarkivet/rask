"""An orphan is a file that no version of a table references. Lance's own cleanup removes most of them once they are old.

It never lists a transaction or deletion file newer than the oldest manifest it keeps, a time these tests call the floor.
Only maintenance's orphan check can delete such a file, so the scan says which orphans Lance will reclaim itself.
"""

import datetime as dt
import math
import os
import time
from collections.abc import Callable
from pathlib import Path

import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest

from lakehouse.lancekit.versions import committed_at
from maintenance.services.orphans import scan_dataset


def _dataset_with_orphan(root: Path, offset_s: float, rel: str = "_transactions/99-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.txn") -> str:
    """A one-version dataset and an unreferenced file at `rel`, modified `offset_s` seconds after its manifest's commit."""
    uri = root / "t.lance"
    lance.write_dataset(pa.table({"id": pa.array([1], pa.int64())}), str(uri), mode="create")
    floor = committed_at(lance.dataset(str(uri)).versions()[0]).timestamp()
    orphan = uri / rel
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"leftover from a commit that never landed")
    os.utime(orphan, (floor + offset_s, floor + offset_s))
    return str(uri)


def test_a_data_file_above_the_floor_is_still_lance_s_to_reclaim(tmp_path: Path) -> None:
    """Lance lists `data/` past the floor. A real cleanup, with its age limit lifted, removes the file and so confirms what
    the scan said."""
    uri = _dataset_with_orphan(tmp_path, 0.5, rel="data/stranded.lance")
    orphan = Path(uri) / "data" / "stranded.lance"
    # The file's time must have passed before the cleanup runs, since Lance does not list a file from the future.
    deadline = time.monotonic() + 10
    while time.time() <= orphan.stat().st_mtime and time.monotonic() < deadline:
        time.sleep(0.05)

    scan = scan_dataset(pafs.LocalFileSystem(), uri, prefix=uri)

    assert [(o.path, o.kind, o.reclaimable_by_lance) for o in scan.orphans] == [("data/stranded.lance", "data", True)]
    lance.dataset(uri).cleanup_old_versions(older_than=dt.timedelta(seconds=0), delete_unverified=True)
    assert not orphan.exists(), "Lance kept a data file above the floor, so the classification is wrong for this pylance"


@pytest.mark.parametrize(
    ("within_second", "lance_s"),
    [
        pytest.param(lambda floor: float(math.floor(floor)), False, id="a-whole-second-listing-cannot-place-it"),
        pytest.param(lambda floor: math.floor(floor) + (floor % 1) / 2, True, id="a-sub-second-listing-places-it-below"),
    ],
)
def test_an_orphan_in_the_floor_s_second_is_lance_s_only_when_its_listing_places_it_below(
    tmp_path: Path, within_second: Callable[[float], float], lance_s: bool
) -> None:
    """pyarrow lists an S3 object's time in whole seconds, so a file from the floor's own second reads as older than the
    floor when it may be newer. The scan must not leave such a file to Lance."""
    uri = _dataset_with_orphan(tmp_path, 0)
    floor = committed_at(lance.dataset(uri).versions()[0]).timestamp()
    listed = within_second(floor)
    orphan = Path(uri) / "_transactions" / "99-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.txn"
    os.utime(orphan, (listed, listed))
    # The scan skips a file that may be newer than its own start, so it starts once the floor's second is over.
    deadline = time.monotonic() + 3
    while time.time() < math.floor(floor) + 1.05:
        assert time.monotonic() < deadline, "the clock did not move"

    scan = scan_dataset(pafs.LocalFileSystem(), uri, prefix=uri)

    assert [(o.kind, o.reclaimable_by_lance) for o in scan.orphans] == [("transactions", lance_s)]
