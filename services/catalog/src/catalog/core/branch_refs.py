"""A branch's reference file, which a recoverable delete removes to hide the branch and an undelete puts back.

It is `_refs/branches/<name>.json` under the table's root (`lance_docs/lance/format/table/branch_tag.md`). The functions
that reach the store block, so call them from a thread.
"""

from pyarrow import fs as pafs

from catalog.core.table_objects import dataset_fs
from lakehouse.lancekit import branch_layout
from lakehouse.storage.options import StorageOptions


def reference(name: str) -> str:
    """The path of the branch's reference file, relative to its table's root."""
    return f"_refs/branches/{branch_layout.ref_file_name(name)}"


def read_reference(location: str, so: StorageOptions, name: str) -> str:
    """The text of the branch's reference file.

    Raises:
        OSError: The file is missing, or the store refused the read.
    """
    filesystem, base = dataset_fs(location, so)
    with filesystem.open_input_stream(f"{base.rstrip('/')}/{reference(name)}") as stream:
        return str(stream.read(), "utf-8")


def reference_stands(location: str, so: StorageOptions, name: str) -> bool:
    """Whether the table at `location` holds a reference file for the branch."""
    filesystem, base = dataset_fs(location, so)
    kind: pafs.FileType = filesystem.get_file_info(f"{base.rstrip('/')}/{reference(name)}").type
    return kind is not pafs.FileType.NotFound


def branch_stands(location: str, so: StorageOptions, name: str) -> bool:
    """Whether the branch still holds a version of its own. Hiding a branch keeps them; Lance's own delete removes them."""
    filesystem, base = dataset_fs(location, so)
    versions = f"{branch_layout.ref_root(base, name)}/_versions"
    listed = filesystem.get_file_info(pafs.FileSelector(versions, allow_not_found=True))
    return any(entry.type == pafs.FileType.File and entry.base_name.endswith(".manifest") for entry in listed)


def write_reference(location: str, so: StorageOptions, name: str, *, text: str) -> None:
    """Write `text`, as `read_reference` returned it, back as the branch's reference file."""
    filesystem, base = dataset_fs(location, so)
    with filesystem.open_output_stream(f"{base.rstrip('/')}/{reference(name)}") as stream:
        stream.write(text.encode())
