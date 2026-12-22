"""Walks a bucket for its Lance datasets, to a bounded depth, and names the prefixes it did not reach.

Control prefixes (`CONTROL_PREFIXES`) are never entered: no governed dataset lives under one, and a walk stopped inside
one would report a gap that blocks the purge for good.
"""

import pyarrow.fs as pafs
from pydantic import BaseModel

from lakehouse.records.control_prefixes import CONTROL_PREFIXES


class Discovery(BaseModel):
    """What one bucket's walk found, and what it did not reach."""

    uris: list[str] = []
    #: Prefixes at the depth limit that may still hold datasets below them. The caller must report each as unscanned.
    truncated: list[str] = []


def _may_hide_a_dataset(fs: pafs.FileSystem, path: str) -> bool:
    """Whether a dataset could lie below `path`: true if it holds a directory, or cannot be listed.

    A dataset is a directory with a `_versions/` child, so a directory holding only files hides none. An unreadable path
    counts as a gap, since calling it clean could let a purge run over ground nobody scanned.
    """
    try:
        children = fs.get_file_info(pafs.FileSelector(path, recursive=False, allow_not_found=True))
    except OSError:
        return True
    return any(child.type == pafs.FileType.Directory for child in children)


def _is_a_prefix_of_an_existing_bucket(fs: pafs.FileSystem, root: str) -> bool:
    """Whether `root` is a key prefix inside a bucket that exists. Raises when the store does not answer.

    pyarrow reports a prefix no object sits under as absent, as it does an unreachable one, so the bucket is asked.
    """
    bucket, _, prefix = root.partition("/")
    if not prefix or fs.type_name != "s3":
        return False
    return bool(fs.get_file_info(bucket).type == pafs.FileType.Directory)


def discover_datasets(fs: pafs.FileSystem, bucket: str, *, max_depth: int = 3) -> Discovery:
    """The Lance datasets under `bucket`: each directory with a `_versions/` child, down to `max_depth` levels.

    A dataset's own directories are not walked, so its branches are not listed.

    Raises:
        FileNotFoundError: The bucket does not exist. It is never reported as empty.
    """
    found = Discovery()

    def _walk(prefix: str, depth: int) -> None:
        try:
            entries = fs.get_file_info(pafs.FileSelector(prefix, recursive=False))
        except FileNotFoundError:
            # Below the root, a prefix can be deleted between its listing and this one, and that must not cost the bucket
            # its whole walk. At the root, only a prefix nothing has been written under yet is empty.
            if depth == 1 and not _is_a_prefix_of_an_existing_bucket(fs, prefix):
                raise
            return
        for info in entries:
            if info.type != pafs.FileType.Directory:
                continue
            name = info.path.rstrip("/").split("/")[-1]
            if name.startswith("__") or name in CONTROL_PREFIXES:
                continue
            marker = fs.get_file_info(f"{info.path}/_versions")
            if marker.type == pafs.FileType.Directory:
                found.uris.append(f"s3://{info.path}")
            elif depth < max_depth:
                _walk(info.path, depth + 1)
            elif _may_hide_a_dataset(fs, info.path):
                found.truncated.append(f"s3://{info.path}")

    _walk(bucket, 1)
    return found
