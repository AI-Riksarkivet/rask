"""A destructive drop: the table's name is removed here, and maintenance's purge deletes its bytes.

A drop is refused while a registered clone reads the table, or when its location holds anything but one table.
"""

import logging
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from typing import Final, cast

import pyarrow.fs as pafs
from lance_namespace import (
    DeregisterTableRequest,
    DeregisterTableResponse,
    DescribeTableRequest,
    DropTableResponse,
    InternalError,
    InvalidTableStateError,
    LanceNamespace,
    ServiceUnavailableError,
    TableNotFoundError,
)

from catalog.core import native
from catalog.core.table_objects import RESERVED_MARKER, dataset_fs
from catalog.services import table_claims
from lakehouse.lancekit.base_refs import decoded_path, decoded_segments, location_in_store, normalise, store_of
from lakehouse.lancekit.table_layout import VERSIONS_DIR, are_the_tables_own
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.problems.ns_errors import PartiallyAppliedError
from lakehouse.records import clone_sources, data_directories
from lakehouse.records.base_registry import RecordedBase
from lakehouse.records.control_prefixes import CONTROL_PREFIXES
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions, on_s3


__all__ = [
    "TableBytesLeftError",
    "clone_readers",
    "destroy_table",
    "empty_the_place",
    "holds_only_its_marker",
    "require_no_clone_reading",
]


log = logging.getLogger(__name__)


#: How often to list and delete before giving up. A later pass finds only what a writer added during the one before.
_DELETE_PASSES: Final = 3


class TableBytesLeftError(PartiallyAppliedError):
    """The table was removed from the catalog, and objects remain at its location."""


def destroy_table(
    ns: LanceNamespace,
    so: StorageOptions,
    segments: list[str],
    *,
    location: str,
    laid_out: bool,
    estate_roots: Sequence[str],
    table_uuid: str,
    claims: table_claims.TableClaims,
    before_removal: Callable[[bool], None] | None = None,
) -> DropTableResponse:
    """Remove a table's name, and leave its bytes for maintenance's purge.

    A request never deletes a table's data, since nothing limits how many objects there are. Only a location without data
    (a declared table's reservation marker, or nothing) is emptied here, with the table's data directories.

    The backend's own DropTable is not used: for a table registered at a nested or non-ASCII location it removes the name
    and deletes nothing (lance 13.0.0). DeregisterTable removes the name and touches no byte.

    Everything is checked before anything changes. Once the name is removed the drop has happened. If the deregister
    fails and the table can no longer be described, the name is taken as removed and the drop goes on.

    Args:
        ns: The table's namespace.
        so: The options that reach the store.
        segments: The table's name.
        location: The location the name resolved to.
        laid_out: Whether the catalog chose the location. If so, every object there is the table's. If not, the objects
            must include a dataset.
        estate_roots: Locations of the platform's own. The table's may not be or contain one of them.
        table_uuid: The table's uuid.
        claims: The database that holds the tables' rows.
        before_removal: Called after every check, right before the name is removed, with whether the location holds data.
            The caller marks the row dropped here, which keeps the location taken until the purge is done. When it
            raises, nothing was changed here.

    Raises:
        InvalidTableStateError: The location is not one a drop may delete, or a registered clone reads the table. Nothing
            was changed.
        ServiceUnavailableError: The table's data directories or its tags could not be read. Nothing was changed.
        TableNotFoundError: The backend has no such table.
        TableBytesLeftError: The name is removed, and a location without data could not be emptied, or the name turned out
            to have another location, whose bytes were left alone.
    """
    stored, spelled = _table_paths(location)
    holds_data = _require_destroyable(location, so, stored, spelled=spelled, laid_out=laid_out, estate_roots=estate_roots)
    table = CATALOG_DELIMITER.join(segments)
    require_no_clone_reading(location, so, table=table)
    directories = data_directories.directories_to_end(claims.database, location, uuid=table_uuid)
    if before_removal is not None:
        before_removal(holds_data)
    removed = _deregister_row(ns, segments, table=table, location=location)
    try:
        if removed is not None and decoded_path(str(removed.location or "")) != decoded_path(location):
            raise InternalError(f"the row removed for {table} named {removed.location!r}, not the location judged")
        if not holds_data:
            empty_the_place(location, so, directories=directories)
    except Exception as exc:
        raise _bytes_left(table, location, exc, held=holds_data) from exc
    if removed is None:
        return DropTableResponse(id=segments, location=location)
    return DropTableResponse(id=removed.id, location=removed.location)


def empty_the_place(location: str, so: StorageOptions, *, directories: list[RecordedBase]) -> None:
    """Delete everything under `location` and in the data `directories`, for a table that holds no data.

    Raises:
        OSError: An object remains, or the store refused a delete.
    """
    stored, spelled = _table_paths(location)
    _delete_everything_under(location, so, stored, spelled=spelled)
    data_directories.delete_directories(directories, so)


def _deregister_row(ns: LanceNamespace, segments: list[str], *, table: str, location: str) -> DeregisterTableResponse | None:
    """Remove the table's name. `None` when the name is gone but the backend's answer was lost."""
    try:
        return cast("DeregisterTableResponse", native.call(ns, "deregister_table", DeregisterTableRequest(id=segments)))  # typed by the method's name
    except TableNotFoundError:
        raise
    except Exception as exc:
        if _still_described(ns, segments):
            raise
        log.warning("drop_deregister_answer_lost", extra={"table": table, "location": location, "error": str(exc)[:300]})
        return None


def _still_described(ns: LanceNamespace, segments: list[str]) -> bool:
    """Whether the table still has its name. `True` also when the backend did not answer."""
    try:
        native.call(ns, "describe_table", DescribeTableRequest(id=segments))
    except TableNotFoundError:
        return False
    except Exception:  # noqa: BLE001 — an unreadable table is one whose row may stand
        return True
    return True


def _bytes_left(table: str, location: str, cause: Exception, *, held: bool) -> TableBytesLeftError:
    """Log that objects remain after the name was removed, and make the error. `held` is whether they are table data."""
    log.error("table_bytes_left_after_drop", extra={"table": table, "location": location, "error": str(cause)[:300], "residue_record": held})
    remedy = (
        "the table no longer resolves; a residue trash record keeps its location held, and the trash purge reclaims the objects"
        if held
        else "the table no longer resolves; its location held no data, and the catalog empties it and ends what the table kept"
    )
    return TableBytesLeftError(
        f"table {table} was removed from the catalog and objects remain at {location}",
        extensions={"table": table, "location": location, "removed_from_catalog": True, "bytes_left": True, "remedy": remedy},
    )


def holds_only_its_marker(location: str, so: StorageOptions) -> bool:
    """Whether `location` holds a declared table's reservation marker and nothing else, so it never held a dataset.

    `False` for an empty location: a dataset may have been deleted there, and its data directories still have to go.

    Raises:
        OSError: The store refused, or could not be reached for, a listing.
    """
    held = [name for path in set(_table_paths(location)) for name in _contents(path, _objects_under(location, so, path))]
    return bool(held) and all(name == RESERVED_MARKER for name in held)


def _table_paths(location: str) -> tuple[str, str]:
    """The two store paths a table's objects are under: the location decoded, and the location as it is spelled.

    Lance writes the dataset at the decoded path. The backend writes the reservation marker at the spelled one.
    """
    anchor = "/" if store_of(location) == "file" else ""
    return f"{anchor}{decoded_path(location)}", f"{anchor}{normalise(location)}"


def _objects_under(location: str, so: StorageOptions, path: str) -> list[str]:
    """Every object under `path`, as a store path. On S3 that includes directory markers.

    Raises:
        OSError: The store refused the listing, or did not answer it.
    """
    if on_s3(location):
        return [stored.path for stored in stored_objects.iter_under(f"s3://{path}", so)]
    fs, _ = dataset_fs(location, so)
    listed = fs.get_file_info(pafs.FileSelector(path, recursive=True, allow_not_found=True))
    return [info.path for info in listed if info.type == pafs.FileType.File]


def _contents(path: str, objects: Iterable[str]) -> list[str]:
    """The names of `objects` relative to `path`, without directory markers."""
    prefix = f"{path.rstrip('/')}/"
    return sorted(name for name in (obj.removeprefix(prefix) for obj in objects) if name and not name.endswith("/"))


def clone_readers(location: str, so: StorageOptions, *, table: str) -> set[str]:
    """The tags of the registered clones that read the table at `location`.

    Raises:
        ServiceUnavailableError: The table's tags could not be listed.
    """
    try:
        return set(clone_sources.clones_reading(location, so))
    except OSError as exc:
        raise ServiceUnavailableError(f"the tags of table {table} could not be listed, so whether a clone reads it is unknown; nothing changed") from exc


def require_no_clone_reading(location: str, so: StorageOptions, *, table: str) -> None:
    """Refuse to destroy a table that a registered clone reads (ADR 0198).

    A clone reads its source's data files where they are. A recoverable drop keeps the bytes and need not ask, but its
    purge must.

    Raises:
        InvalidTableStateError: The table has a registered clone's tag.
        ServiceUnavailableError: The table's tags could not be listed.
    """
    if readers := clone_readers(location, so, table=table):
        log.warning("destroy_refused_clone_source", extra={"table": table, "location": location, "clones": readers})
        raise InvalidTableStateError(
            f"table {table} cannot be destroyed while {len(readers)} registered clone(s) read its files: drop or deregister the clones first, "
            "or drop it recoverably"
        )


def _require_destroyable(location: str, so: StorageOptions, stored: str, *, spelled: str, laid_out: bool, estate_roots: Sequence[str]) -> bool:
    """Refuse a location that is not one table's bytes. Otherwise return whether it holds more than a reservation marker.

    Raises:
        InvalidTableStateError: The location is a store root, is or contains an estate root, crosses a control prefix, or
            holds objects that are not the table's.
    """
    segments = decoded_segments(location)
    if segments is None or (store_of(location) != "file" and len(segments) < 2):
        raise InvalidTableStateError(f"the table's location {location!r} names no single place below a store root, so the drop deletes nothing")
    if crossed := sorted(CONTROL_PREFIXES.intersection(segments)):
        raise InvalidTableStateError(f"the table's location {location!r} crosses the control prefix(es) {crossed}, so the drop deletes nothing")
    if any(root and location_in_store(location, root) for root in estate_roots):
        raise InvalidTableStateError(f"the table's location {location!r} holds an estate root, so the drop deletes nothing")
    held = _contents(stored, _objects_under(location, so, stored))
    holds_data = bool(held) and held != [RESERVED_MARKER]
    if holds_data and not are_the_tables_own(held, laid_out=laid_out):
        log.warning("drop_refused_not_a_dataset", extra={"location": location, "objects": held[:5], "count": len(held)})
        raise InvalidTableStateError(
            f"the table's location {location!r} holds {len(held)} object(s) and no {VERSIONS_DIR}/, so it is not a Lance table and the drop deletes nothing"
        )
    if spelled != stored:
        stray = [name for name in _contents(spelled, _objects_under(location, so, spelled)) if name != RESERVED_MARKER]
        if stray:
            log.warning("drop_refused_foreign_objects", extra={"location": location, "objects": stray[:5], "count": len(stray)})
            raise InvalidTableStateError(
                f"the table's location {location!r}, as spelled, holds {len(stray)} object(s) beside its reservation marker, so the drop deletes nothing"
            )
    return holds_data


def _delete_everything_under(location: str, so: StorageOptions, stored: str, *, spelled: str) -> None:
    """Delete every object under both paths, and check that none is left.

    `_versions/` goes last, so that a delete that stops half-way leaves what the purge still sees as a dataset and can
    finish.

    Raises:
        OSError: An object remains after every pass, or the store refused a delete.
    """
    paths = sorted({stored, spelled})
    versions = f"{stored.rstrip('/')}/{VERSIONS_DIR}/"
    for _ in range(_DELETE_PASSES):
        held = [obj for path in paths for obj in _objects_under(location, so, path)]
        if not held:
            return
        stored_objects.delete_objects(location, so, [obj for obj in held if not obj.startswith(versions)])
        stored_objects.delete_objects(location, so, [obj for obj in held if obj.startswith(versions)])
        if not on_s3(location):
            _delete_local_directories(location, so, [versions.rstrip("/"), *paths])
    left = [obj for path in paths for obj in _objects_under(location, so, path)]
    if left:
        raise OSError(f"{len(left)} object(s) remain under {location} after {_DELETE_PASSES} delete passes: {left[:5]}")


def _delete_local_directories(location: str, so: StorageOptions, paths: list[str]) -> None:
    """Delete the directories at `paths`. One that is already gone counts as deleted."""
    fs, _ = dataset_fs(location, so)
    for path in paths:
        with suppress(FileNotFoundError):
            fs.delete_dir(path)
