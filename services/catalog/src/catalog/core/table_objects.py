"""Reads and deletes a table's own objects on the store.

`describe_table` answers a location percent-encoded, and the store's key is that location decoded once. Every function
here takes the encoded form.
"""

import logging
from collections.abc import Sequence
from typing import Any, Final

import lance
import pyarrow.fs as pafs
from lance_namespace import (
    InternalError,
    InvalidInputError,
)

from catalog.core.config import shared_lance_session
from catalog.core.run_context import CREATE_ATTEMPT_PROPERTY
from lakehouse.lancekit import manifest_names
from lakehouse.lancekit.base_refs import decoded_path, decoded_segments
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions, on_s3, s3_filesystem


__all__ = [
    "RESERVED_MARKER",
    "data_object_sizes",
    "dataset_fs",
    "delete_table_object",
    "discard_detached_manifest",
    "holds_a_version",
    "object_sizes",
    "object_store_path",
    "relative_location",
    "verify_fragment_data_files",
    "written_by_create",
]

log = logging.getLogger(__name__)


#: The marker DeclareTable writes at a table's location, so that its directory exists before any data does.
RESERVED_MARKER: Final = ".lance-reserved"


def relative_location(location: str, *, root: str) -> str:
    """The decoded key of `location` under `root`, as RegisterTable takes it to attach the table again.

    The backend refuses an absolute location and takes a relative one literally, so an encoded one would name a place
    where the table is not.

    Args:
        location: The table's absolute location, as `describe_table` answers it.
        root: The root the namespace is connected at, which is its warehouse's.

    Raises:
        InternalError: `location` is not under `root`.
    """
    under, base = decoded_segments(location), decoded_segments(root)
    if under is None or base is None or len(under) <= len(base) or under[: len(base)] != base:
        raise InternalError(f"the location {location!r} names no place under its namespace root {root!r}, so the table cannot be re-attached there")
    return "/".join(under[len(base) :])


def dataset_fs(uri: str, so: StorageOptions) -> tuple[pafs.FileSystem, str]:
    """The filesystem that holds `uri`, and the decoded path of `uri` on it. pyarrow takes an S3 path literally."""
    if on_s3(uri):
        return s3_filesystem(so), decoded_path(uri)
    resolved, path = pafs.FileSystem.from_uri(uri)
    return resolved, path


def holds_a_version(location: str, so: StorageOptions) -> bool:
    """Whether the table at `location` has a committed version. One that has none is only declared.

    Ask here and never the `dir` backend, whose own answer is wrong in two cases (pylance 13): it finds no storage for a
    table at a nested or non-ASCII path, and it counts a staged manifest that was never committed.
    """
    fs, path = dataset_fs(location, so)
    listed = fs.get_file_info(pafs.FileSelector(f"{path.rstrip('/')}/_versions", allow_not_found=True))
    return any(info.type == pafs.FileType.File and manifest_names.committed_version(info.base_name) is not None for info in listed)


def written_by_create(location: str, so: StorageOptions, attempt: str) -> lance.LanceDataset | None:
    """The table at `location` if the create `attempt` wrote its first version, or `None`.

    Raises:
        OSError: The store did not answer, or the first version was cleaned up.
        ValueError: No dataset is at `location`.
    """
    opened = open_dataset(location, storage_options=so.in_clear(), session=shared_lance_session())
    transaction = opened.read_transaction(1)
    written = transaction is not None and (transaction.transaction_properties or {}).get(CREATE_ATTEMPT_PROPERTY) == attempt
    return opened if written else None


def verify_fragment_data_files(location: str, so: StorageOptions, fragments: list[dict[str, Any]]) -> None:
    """Refuse a commit whose data files are missing from the store or have another size than it declares.

    Either would make the new version unreadable: Lance finds a file's footer by the declared size. A file that declares
    no size is accepted.

    Args:
        location: The directory of the branch committed to, which for main is the table's root.
        so: The storage options to read with.
        fragments: The commit's fragments as JSON, none of whose files names a base.

    Raises:
        InvalidInputError: A file is absent under `<location>/data/`, or its size differs.
    """
    fs, base = dataset_fs(location, so)
    prefix = base.rstrip("/") + "/data/"
    # Given a list, pyarrow looks the objects up concurrently.
    declared = [
        (str(rel), data_file.get("file_size_bytes"))
        for frag in fragments
        for data_file in frag.get("files") or []
        if isinstance(data_file, dict) and (rel := data_file.get("path"))
    ]
    infos = fs.get_file_info([prefix + rel for rel, _ in declared]) if declared else []
    missing = [rel for (rel, _), info in zip(declared, infos, strict=True) if info.type == pafs.FileType.NotFound]
    if missing:
        raise InvalidInputError(
            f"commit references {len(missing)} data file(s) not present under the table location (did the direct write target the wrong prefix?): {missing[:5]}"
        )
    resized = [(rel, size, info.size) for (rel, size), info in zip(declared, infos, strict=True) if size is not None and size != info.size]
    if resized:
        raise InvalidInputError(
            f"commit refused: {len(resized)} data file(s) declare a file_size_bytes the object does not have, as (path, declared, actual): {resized[:5]}"
        )


def object_sizes(uris: Sequence[str], *, so: StorageOptions) -> list[int | None]:
    """The size of each object, or `None` for one that is absent."""
    if uris and all(on_s3(uri) for uri in uris):
        infos = s3_filesystem(so).get_file_info([uri.removeprefix("s3://") for uri in uris])
    else:
        infos = [fs.get_file_info(path) for fs, path in (dataset_fs(uri, so) for uri in uris)]
    return _file_sizes(infos)


def _file_sizes(infos: Sequence[pafs.FileInfo]) -> list[int | None]:
    return [None if info.type != pafs.FileType.File else int(info.size) for info in infos]


def data_object_sizes(location: str, relative: Sequence[str], *, so: StorageOptions) -> list[int | None]:
    """The size of each object under `<location>/data/`, or `None` for one that is absent.

    `location` is the directory of the branch, which for main is the table's root.
    """
    fs, base = dataset_fs(location, so)
    prefix = base.rstrip("/") + "/data/"
    return _file_sizes(fs.get_file_info([prefix + path for path in relative]))


def object_store_path(location: str) -> str:
    """`location` as Lance's object store names it: decoded, with no scheme and no bucket."""
    decoded = decoded_path(location)
    return decoded.partition("/")[2] if on_s3(location) else decoded


def discard_detached_manifest(location: str, so: StorageOptions, version: int) -> None:
    """Delete the manifest of a detached version, if it can. A failure is logged and never raised."""
    delete_table_object(location, so, f"_versions/{manifest_names.detached_name(version)}")


def delete_table_object(location: str, so: StorageOptions, relative: str) -> None:
    """Delete the object at `<location>/<relative>`.

    A failure is logged and never raised, so pass only an object that does no harm if it stays. pyarrow's own delete is
    not used: it writes a marker object for the parent directory.
    """
    try:
        base = decoded_path(location) if on_s3(location) else dataset_fs(location, so)[1]
        stored_objects.delete_objects(location, so, [f"{base.rstrip('/')}/{relative}"])
    except Exception:
        log.warning("catalog_table_object_left", extra={"location": location, "object": relative}, exc_info=True)
