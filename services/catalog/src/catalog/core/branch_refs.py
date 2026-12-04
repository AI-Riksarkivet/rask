"""A branch's reference file, read and written where a recoverable delete hides the branch ([[LH-429]]).

``lance_docs/lance/format/table/branch_tag.md`` § Branch Metadata Path: ``_refs/branches/<name>.json`` under the table's
root, the name URL-encoded (:func:`lakehouse.lancekit.branch_layout.ref_file_name`).

Every function is BLOCKING IO; callers threadpool it.
"""

from pyarrow import fs as pafs

from catalog.core.table_objects import dataset_fs
from lakehouse.lancekit import branch_layout
from lakehouse.storage.options import StorageOptions


def reference(name: str) -> str:
    """The reference file of the branch ``name``, relative to its table's root."""
    return f"_refs/branches/{branch_layout.ref_file_name(name)}"


def read_reference(location: str, so: StorageOptions, name: str) -> str:
    """The text of the reference file of the branch ``name`` of the table at ``location``.

    Raises:
        OSError: The file is missing, or the store refused the read.
    """
    filesystem, base = dataset_fs(location, so)
    with filesystem.open_input_stream(f"{base.rstrip('/')}/{reference(name)}") as stream:
        return stream.read().decode()


def reference_stands(location: str, so: StorageOptions, name: str) -> bool:
    """Whether the table at ``location`` holds a reference file for the branch ``name``."""
    filesystem, base = dataset_fs(location, so)
    return filesystem.get_file_info(f"{base.rstrip('/')}/{reference(name)}").type != pafs.FileType.NotFound


def branch_stands(location: str, so: StorageOptions, name: str) -> bool:
    """Whether the branch ``name`` of the table at ``location`` still holds a version of its own, a
    ``tree/<name>/_versions/*.manifest`` (``lance_docs/lance/format/table/branch_tag.md`` § Branch Dataset Layout): a
    hide keeps them, and only Lance's own branch delete removes them."""
    filesystem, base = dataset_fs(location, so)
    versions = f"{branch_layout.ref_root(base, name)}/_versions"
    listed = filesystem.get_file_info(pafs.FileSelector(versions, allow_not_found=True))
    return any(entry.type == pafs.FileType.File and entry.base_name.endswith(".manifest") for entry in listed)


def write_reference(location: str, so: StorageOptions, name: str, *, text: str) -> None:
    """Put back the reference file of the branch ``name`` of the table at ``location`` as ``text``, the file's own text."""
    filesystem, base = dataset_fs(location, so)
    with filesystem.open_output_stream(f"{base.rstrip('/')}/{reference(name)}") as stream:
        stream.write(text.encode())
