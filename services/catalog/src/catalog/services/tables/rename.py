"""A table's rename. The name moves, and no data is read, written or deleted."""

import logging
from collections.abc import Callable

from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    RegisterTableRequest,
    TableAlreadyExistsError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.core.identifiers import rename_destination
from catalog.core.table_objects import holds_a_version, relative_location
from catalog.services import request_lease, table_claims
from catalog.services.tables.creation import existing_location
from lakehouse.database import Database
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.storage.options import StorageOptions


__all__ = [
    "RenameDetail",
    "Reparent",
    "rename_table",
]


log = logging.getLogger(__name__)


class Reparent(BaseModel):
    """How a rename into another namespace moves what the table inherits its grants from."""

    model_config = ConfigDict(frozen=True)

    #: Moves it to the destination, before the name moves. `ConcurrentModificationError` means that nothing moved, and
    #: `ServiceUnavailableError` that it may have, so call `put_back`.
    leave: SkipValidation[Callable[[], None]]
    #: Records the table as a child of the destination, once its name is registered there.
    arrive: SkipValidation[Callable[[], None]]
    #: Returns it to the source, when the rename is undone. When this raises, it may not have been returned.
    put_back: SkipValidation[Callable[[], None]]
    #: The object the table inherits from before the move.
    left: str
    #: The object it inherits from after the move.
    entered: str


def rename_table(
    ns: LanceNamespace,
    source: table_claims.ResolvedTable,
    new_table_name: str,
    *,
    new_namespace_id: list[str] | None,
    so: StorageOptions,
    database: Database,
    root: str,
    force: bool = False,
    reparent: Reparent | None = None,
    admitted: Callable[[], None] | None = None,
) -> tuple[list[str], str]:
    """Rename a table by deregistering its name and registering the new one at the same location.

    The rename is first recorded on the table's row, and that write decides between concurrent requests: only one can
    record a step on a row. The backend does not decide this. Two deregisters of one name both succeed there, and a
    register at a location that is taken succeeds too (pylance 12.0.0).

    The backend calls are not one transaction. When a request stops between them, its row still owes the rename. The
    catalog later completes it if the new name is registered, withdraws it if the old one is, and registers the new name
    if neither is.

    What the table inherits its grants from moves before the name does. In the other order, the table would for a moment
    have its new name while everyone with access to the old namespace could still read it.

    Args:
        ns: The table's namespace.
        source: The table, as its name resolved when the request arrived.
        new_table_name: The last segment of the new name.
        new_namespace_id: The namespace to move to. `None` keeps the table in its own.
        so: The options that reach the store.
        database: The catalog's database.
        root: The root that the namespace's locations are relative to.
        force: Whether the caller overrides the table's protection.
        reparent: How to move what the table inherits from, for a rename into another namespace.
        admitted: Called once the new name is registered. When it raises, the rename is undone and the error is raised.

    Returns:
        The new name's segments and the table's location, which does not change.

    Raises:
        InvalidInputError: The new name is empty or the same as the old one, or the table is in the root namespace.
        TableNotFoundError: The table does not exist, or was declared and never written.
        TableAlreadyExistsError: The new name is taken.
        ProtectedTableError: The table is protected and `force` is not set. Nothing changed.
        ConcurrentModificationError: Another request is at work on the table, or this one took so long that the catalog
            settled the rename.
        LeftToTheCatalogError: The new name is registered, but the rename could not be cleared from the row. The catalog
            completes it.
    """
    segments = source.segments
    if not new_table_name.strip():
        raise InvalidInputError("new_table_name is required")
    new_segments = rename_destination(segments, new_namespace_id, new_table_name)
    if new_segments == segments:
        raise InvalidInputError("the rename destination is identical to the source")
    source_uri = _renamed_location(ns, segments, new_segments, source=source, so=so)
    # The backend refuses an absolute location. Branches name the table's root by its absolute path, so they keep working.
    location = relative_location(source_uri, root=root)
    source_id, dest_id = CATALOG_DELIMITER.join(segments), CATALOG_DELIMITER.join(new_segments)
    detail = RenameDetail(destination=new_segments, location=location, left=reparent.left if reparent else None, entered=reparent.entered if reparent else None)
    marked = table_claims.mark(database, source, step="rename", verb="rename", force=force, detail=detail.model_dump())
    move = _Move(
        ns=ns,
        database=database,
        marked=marked,
        detail=detail,
        segments=segments,
        new_segments=new_segments,
        location=location,
        source_id=source_id,
        dest_id=dest_id,
    )
    put_back = _move_inheritance_to_the_destination(move, reparent)
    try:
        ns.deregister_table(DeregisterTableRequest(id=segments))
    except Exception:
        _withdraw(move, put_back)
        raise
    _register_destination(move, put_back)
    _arrive(move, put_back, reparent=reparent, admitted=admitted)
    try:
        settled = table_claims.settle(database, marked, name=dest_id)
    except Exception as exc:
        table_claims.leave_to_the_catalog(database, marked)
        request_lease.raise_as_landed(f"the rename of {source_id} to {dest_id}", exc)
        raise
    if not settled:
        # This request took longer than its lease. The rename may stand or not, so nothing is undone here.
        log.warning("rename_settled_by_the_catalog", extra={"source": source_id, "destination": dest_id})
        raise ConcurrentModificationError(f"cannot confirm the rename of {source_id}: it outlived its lease and the catalog settled it; describe it")
    return new_segments, source_uri


class RenameDetail(BaseModel):
    """What a rename records on the table's row, so that the catalog can settle it when the request stops."""

    model_config = ConfigDict(frozen=True)

    #: The new name.
    destination: list[str]
    #: The location relative to the namespace's root, decoded, as RegisterTable takes it.
    location: str
    #: The object the table inherits from before the move. `None` when it stays in its namespace.
    left: str | None = None
    #: The object it inherits from after the move.
    entered: str | None = None
    #: The new name was refused, so the catalog must withdraw the rename even where the new name is registered.
    undoing: bool = False


class _Move(BaseModel):
    """A rename that is recorded on the table's row."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ns: SkipValidation[LanceNamespace]
    database: SkipValidation[Database]
    marked: table_claims.Marked
    detail: RenameDetail
    segments: list[str]
    new_segments: list[str]
    location: str
    source_id: str
    dest_id: str


def _renamed_location(ns: LanceNamespace, segments: list[str], new_segments: list[str], *, source: table_claims.ResolvedTable, so: StorageOptions) -> str:
    """The table's location, once the table is known to be written and the new name to be free."""
    source_uri = source.location
    if source_uri is None or not holds_a_version(source_uri, so):
        raise TableNotFoundError(f"table not found: {'.'.join(segments)}")
    if len(segments) == 1:
        raise InvalidInputError(
            f"cannot rename {'.'.join(segments)}: it is a root-namespace table, which the directory catalog stores "
            "under V1 compatibility naming (<name>.lance) where the location IS the name. The spec's rule is that such "
            "a rename transitions the table to V2 hash-based naming, which relocates its data — unbounded work this "
            "door will not do in a request. Move the table into a namespace first."
        )
    # A name that is only declared counts as taken. Using it would skip `register_table`, which is what decides between two
    # renames to one name.
    if existing_location(ns, new_segments) is not None:
        raise TableAlreadyExistsError(f"table already exists: {'.'.join(new_segments)}")
    return source_uri


def _move_inheritance_to_the_destination(move: _Move, reparent: Reparent | None) -> Callable[[], None] | None:
    """Move what the table inherits from, and return how to put it back. `None` when nothing was to be moved."""
    if reparent is None:
        return None
    try:
        reparent.leave()
    except ConcurrentModificationError:
        _withdraw(move, None)
        raise
    except Exception:
        _withdraw(move, reparent.put_back)
        raise
    return reparent.put_back


def _withdraw(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Put the inheritance back, then clear the rename from the row.

    The rename is left to the catalog if the old name is not there or the inheritance could not be put back. A failure is
    logged, so that the caller can raise what made it undo the rename.
    """
    if put_back is not None:
        if not table_claims.resolves_at(move.ns, move.segments, move.marked.path):
            # The catalog may finish this rename. A move back that OpenFGA carried out after that would stay.
            table_claims.leave_to_the_catalog(move.database, move.marked)
            return
        try:
            put_back()
        except Exception as exc:
            log.exception("rename_parent_not_put_back", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]})
            table_claims.leave_to_the_catalog(move.database, move.marked)
            return
    table_claims.put_back(move.ns, move.database, move.marked)


def _arrive(move: _Move, put_back: Callable[[], None] | None, *, reparent: Reparent | None, admitted: Callable[[], None] | None) -> None:
    """Ask `admitted` whether the new name may stand, and undo the rename if not. Then call `reparent.arrive`."""
    if admitted is not None:
        try:
            admitted()
        except Exception:
            _undo_arrival(move, put_back)
            raise
    if reparent is not None:
        try:
            reparent.arrive()
        except Exception as exc:
            # The rename has happened, so the request must not fail.
            log.exception("rename_arrival_not_settled", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]})


def _undo_arrival(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Undo a rename whose new name is registered and was refused. A failure is logged, and the catalog finishes the undo.

    The undo is recorded on the row first. Otherwise the catalog would find the new name registered and complete the
    rename under the name that was refused. When the catalog has already taken the rename over, nothing is undone here.
    """
    try:
        owed = table_claims.record(move.database, move.marked, move.detail.model_copy(update={"undoing": True}).model_dump())
    except LanceNamespaceError as exc:
        # The undo goes on. If the backend fails too, the catalog does not know that this rename was refused.
        log.error("rename_undoing_not_recorded", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]})
    else:
        if not owed:
            log.warning("rename_settled_by_the_catalog", extra={"source": move.source_id, "destination": move.dest_id})
            return
    try:
        move.ns.deregister_table(DeregisterTableRequest(id=move.new_segments))
        move.ns.register_table(RegisterTableRequest(id=move.segments, location=move.location))
    except Exception as exc:
        log.exception("rename_refused_arrival_not_undone", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]})
        table_claims.leave_to_the_catalog(move.database, move.marked)
        return
    _withdraw(move, put_back)


def _register_destination(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Register the new name. When that fails, register the old name again, or leave the rename to the catalog."""
    try:
        move.ns.register_table(RegisterTableRequest(id=move.new_segments, location=move.location))
    except Exception:
        # The register may have succeeded with its answer lost. Registering the old name too would then leave two names on
        # one location.
        if table_claims.resolves_at(move.ns, move.new_segments, move.marked.path) is not False:
            table_claims.leave_to_the_catalog(move.database, move.marked)
            raise
        try:
            move.ns.register_table(RegisterTableRequest(id=move.segments, location=move.location))
        except Exception as restore:
            # The table has no name until the catalog registers one of the two.
            log.error("rename_source_pointer_lost", extra={"source": move.source_id, "location": move.location, "error": str(restore)}, exc_info=restore)
            table_claims.leave_to_the_catalog(move.database, move.marked)
        else:
            _withdraw(move, put_back)
        raise
