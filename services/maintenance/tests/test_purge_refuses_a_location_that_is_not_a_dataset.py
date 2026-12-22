"""The purge deletes everything beneath the location a trash record names, so a wrong record could delete live data.

It deletes only a Lance dataset, which it knows by its `_versions/` directory.
"""

from pathlib import Path

import pytest

from lakehouse.storage.options import StorageOptions
from maintenance.services.purge import NotADatasetRootError, delete_location


def _dataset(root: Path) -> str:
    """A directory that looks like a Lance dataset."""
    (root / "_versions").mkdir(parents=True)
    (root / "_versions" / "1.manifest").write_bytes(b"x" * 32)
    (root / "data").mkdir()
    (root / "data" / "a.lance").write_bytes(b"y" * 64)
    return f"file://{root}"


@pytest.mark.parametrize(
    "spelled",
    [
        pytest.param("not-a-dataset", id="no-versions-marker"),
        # The table lies at `t x`. A directory really named `t%20x` holds someone else's object, so neither is deleted.
        pytest.param("t%20x", id="a-foreign-object-under-its-spelling"),
    ],
)
def test_a_directory_that_is_not_a_dataset_is_refused(tmp_path: Path, spelled: str) -> None:
    _dataset(tmp_path / "t x")
    for stray in (tmp_path / "not-a-dataset", tmp_path / "t%20x"):
        stray.mkdir()
        (stray / "someones-real-file.txt").write_bytes(b"z" * 128)

    with pytest.raises(NotADatasetRootError) as caught:
        delete_location(f"file://{tmp_path}/{spelled}", StorageOptions())

    assert spelled in str(caught.value), f"the refusal does not name the location: {caught.value}"
    kept = [tmp_path / "not-a-dataset" / "someones-real-file.txt", tmp_path / "t%20x" / "someones-real-file.txt", tmp_path / "t x" / "data" / "a.lance"]
    assert all(path.exists() for path in kept), "the refusal did not actually stop the delete"


def test_an_absent_location_is_still_idempotent_success(tmp_path: Path) -> None:
    """A purge that stopped after the delete, before its record was cleared, runs again and must be able to finish."""
    deleted_bytes, deleted_files = delete_location(f"file://{tmp_path / 'gone'}", StorageOptions())

    assert (deleted_bytes, deleted_files) == (0, 0), "an absent location should reclaim nothing and raise nothing"


def test_an_empty_directory_is_deleted_rather_than_refused(tmp_path: Path) -> None:
    """A purge that stopped halfway may leave an empty directory behind."""
    empty = tmp_path / "empty.lance"
    empty.mkdir()

    deleted_bytes, deleted_files = delete_location(f"file://{empty}", StorageOptions())

    assert (deleted_bytes, deleted_files) == (0, 0)
    assert not empty.exists(), "an empty leftover directory was not reclaimed"
