"""A table's rename: its pointer moves while the rename is owed on the table's row, and no data byte is read, written or
deleted."""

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
from catalog.services import table_claims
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
    """How a rename into another namespace takes along where its table inherits from, a step at a time, each called
    from the rename's thread while it owes the rename on the table's row (:func:`rename_table`): ``leave`` before the
    name moves, ``arrive`` once the destination is registered, ``put_back`` for a rename that is undone. ``left`` and
    ``entered`` name the two objects, which the mark records for the catalog's timer.
    """

    model_config = ConfigDict(frozen=True)

    #: Move it to the destination, before the name moves. When it raises, it has returned what it may have moved.
    leave: SkipValidation[Callable[[], None]]
    #: Name the table a child of the destination, once its name is registered there.
    arrive: SkipValidation[Callable[[], None]]
    #: Return it to the source, for a rename that is undone.
    put_back: SkipValidation[Callable[[], None]]
    #: The object the table inherits from before the move, and the one it inherits from after.
    left: str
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
    reparent: Reparent | None = None,
    admitted: Callable[[], None] | None = None,
) -> tuple[list[str], str]:
    """Rename a table by moving its POINTER. No data byte is read, written or deleted.

    A rename is a namespace-layer remap — Lance has no format-level rename, and the spec's request
    carries identifiers and no location. lance-ns V2 stores a table at ``<hash>_<object_id>`` with the
    mapping in the ``__manifest`` table; the hash is there for object-store throughput and for
    create/delete/recreate conflict prevention, and the spec says the ``object_id`` suffix "ensures
    uniqueness and aids debugging" (`lance_docs/ns_catalog/catalog/dir/index.md`, *Manifest Table Directory*). It is a
    label, not the resolution path. So the whole rename is: take the location's claim for the
    destination, deregister the source, and register the destination id at the source's location.

    That makes it **O(1) in the dataset**, which is the point. The cost of a rename used to be the
    dataset's size, paid inside a request handler that answered 200 — unbounded work no pod sizing
    fixes. Three failure modes go with
    it: the half-copy, the non-atomic source delete that could strand bytes, and the read-rewrite that
    would have collapsed version history.

    MEASURED on the ``dir`` backend the chart runs (``LANCE_REST_IMPL=dir``, pylance 10.0.0,
    2026-09-04): after the two calls, ``describe_table`` on the destination resolves to the source's
    own location, with rows and version history intact and the directory keeping its old object_id
    suffix.

    **A V1 ROOT-namespace table is REFUSED.** Compatibility mode stores those at ``<name>.lance``,
    where the location IS the name, and the spec's own rule is that renaming one "transitions to the
    V2 hash-based path naming" — a relocation. Serving it with a byte copy would put the unbounded
    work straight back; rask's ``require_parent`` guard means no table reachable through these doors
    has that shape, so the refusal costs nothing and names the reason.

    Returns ``(new_segments, location)`` — the location UNCHANGED, because that is the property.
    Raises ``TableNotFoundError`` (source missing / declared-only), ``TableAlreadyExistsError``
    (destination taken) or ``ConcurrentModificationError`` (another rename or registration holds the
    location) so the endpoint maps 404 / 409 / 409.

    THE TABLE'S ROW IS THE ARBITRATION ([[LH-204]]). ``source`` is the table the request's name resolved to when it
    reached the door, its location and the row holding it as read then (ADR 0173 §7, [[LH-521]]). Before either backend
    call the rename is owed on that row, which lands only on the row at the revision the resolution read with nothing
    else owed (:func:`table_claims.mark`), so of N concurrent renames of one source exactly one marks the row and the rest
    answer code 14, and so does a rename of a table a drop or deregister is acting on. Nothing in the backend can do
    this: measured on pylance 12.0.0 (lh204 m1), concurrent deregisters of one id all succeed and a register at an
    occupied location commits, so eight barrier-threaded renames left eight live ids on one dataset, 4 of 4 rounds. A
    registration of any name at this location is refused while the row holds it, whatever it owes.

    The two backend calls are not one transaction. A request that stops between them leaves the rename owed on the row,
    its destination and where the table inherits from recorded with it, and the catalog's timer settles it on what
    ``__manifest`` shows (``catalog.api.name_steps``): finished where the destination resolves, withdrawn where the
    source does, and the destination registered where neither does.

    WHERE THE TABLE INHERITS FROM MOVES WHILE THE RENAME IS OWED ([[LH-568]]). ``reparent`` is how a rename into another
    namespace takes it along (:class:`Reparent`). It leaves the source, arrives and is put back while this request owes the
    rename, so that move and the name's have the one arbiter. It leaves the source BEFORE the name moves, because the two
    are not one transaction either: a table that inherits from the namespace it is about to enter is read by nobody its
    move would not admit, while one already named there and still inheriting from the namespace it left is read by
    everyone the move should have shut out. When leaving raises, the step has returned what it may have moved, and the
    rename is withdrawn. Whenever the rename is undone the move is put back first, and only then is the step cleared. It
    arrives once the destination is registered, before the step is cleared, so nothing else acts on the table until its
    edges are whole.

    ``admitted`` is asked once the destination is registered, before the table arrives: one that raises refuses the
    name there, and the rename is undone (the destination deregistered, the source registered again, the move put back)
    before what it raised is raised. A cascade dropping the destination's namespace refuses so: it fenced the namespace
    before it listed, so a name registered beneath it after the listing is one it never drops.
    """
    segments = source.segments
    if not new_table_name.strip():
        raise InvalidInputError("new_table_name is required")
    new_segments = rename_destination(segments, new_namespace_id, new_table_name)
    if new_segments == segments:
        raise InvalidInputError("the rename destination is identical to the source")
    source_uri = _renamed_location(ns, segments, new_segments, source=source, so=so)
    # RELATIVE, because the dir backend refuses an absolute URI here ("Absolute URIs are not allowed
    # for register_table"): the key the source's location decodes to under the namespace connection's
    # own root, ``root``, as both undrops re-attach a table (:func:`relative_location`, [[LH-528]]).
    # NO BRANCH GUARD, and its absence is a decision. A branch is a shallow clone referencing its
    # source root by ABSOLUTE path, so a byte-copy rename would orphan every branch. The pointer move copies and deletes
    # nothing: measured on the `dir` backend, `branches.list()` after a rename returns the identical entry and the data
    # reads back, because the bytes never moved. Re-adding a refusal would decline a safe operation.
    location = relative_location(source_uri, root=root)
    source_id, dest_id = CATALOG_DELIMITER.join(segments), CATALOG_DELIMITER.join(new_segments)
    # THE MARK IS THE WHOLE OF THIS DOOR'S RACE ARBITRATION: the loser of two renames of one source finds the row changed
    # since it read it, or owing the winner's rename, and answers code 14 before touching the backend. What the catalog's
    # timer needs to settle a rename this request leaves rides the mark.
    detail = RenameDetail(destination=new_segments, location=location, left=reparent.left if reparent else None, entered=reparent.entered if reparent else None)
    marked = table_claims.mark(database, source, step="rename", verb="rename", detail=detail.model_dump())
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
    if not table_claims.settle(database, marked, name=dest_id):
        # The step outlived the lease a request is given, and the catalog settled it on what ``__manifest`` shows: this
        # request undoes nothing.
        log.warning("rename_settled_by_the_catalog", extra={"source": source_id, "destination": dest_id})
        raise ConcurrentModificationError(f"cannot confirm the rename of {source_id}: it outlived its lease and the catalog settled it; describe it")
    return new_segments, source_uri


class RenameDetail(BaseModel):
    """What a rename owes on its row beside its step, for the catalog's timer to settle it with no request left."""

    model_config = ConfigDict(frozen=True)

    #: The name the table moves to.
    destination: list[str]
    #: The key its location decodes to under its namespace's root, which RegisterTable takes.
    location: str
    #: The object it inherits from before the move, and the one after, for a rename into another namespace.
    left: str | None = None
    entered: str | None = None
    #: Its request is undoing it, the destination having refused the name: the catalog's timer withdraws it, never
    #: finishing it under the destination.
    undoing: bool = False


class _Move(BaseModel):
    """A rename past its mark: what it moves between and the step it owes."""

    # `arbitrary_types_allowed` for `ns` and `database`: neither is a pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # A namespace connection is opaque: what the rename was handed is what it uses, a stand-in in a test included.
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
    """The location of the written table ``source`` a rename moves from ``segments`` to the free name ``new_segments``."""
    source_uri = source.location
    if source_uri is None or not holds_a_version(source_uri, so):
        # Missing OR declared-but-unwritten → nothing to repoint (404, symmetric with every op that
        # requires a written table).
        raise TableNotFoundError(f"table not found: {'.'.join(segments)}")
    if len(segments) == 1:
        raise InvalidInputError(
            f"cannot rename {'.'.join(segments)}: it is a root-namespace table, which the directory catalog stores "
            "under V1 compatibility naming (<name>.lance) where the location IS the name. The spec's rule is that such "
            "a rename transitions the table to V2 hash-based naming, which relocates its data — unbounded work this "
            "door will not do in a request. Move the table into a namespace first."
        )
    # The destination must be free in EVERY form, checked BEFORE anything is touched. A declared-only
    # stub is TAKEN, never adopted: adopting one skips `register_table`, which is what arbitrates two
    # concurrent renames into the SAME destination name — the source-side race is arbitrated by the
    # location claim below, and the two together are what make this door safe under concurrency.
    if existing_location(ns, new_segments) is not None:
        raise TableAlreadyExistsError(f"table already exists: {'.'.join(new_segments)}")
    return source_uri


def _move_inheritance_to_the_destination(move: _Move, reparent: Reparent | None) -> Callable[[], None] | None:
    """Move where the table inherits from to the destination: how to put it back, ``None`` when nothing moves along."""
    if reparent is None:
        return None
    try:
        reparent.leave()
    except Exception:
        # A leave that raises has returned what it may have moved, and the rename is withdrawn.
        _withdraw(move, None)
        raise
    return reparent.put_back


def _withdraw(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Withdraw a rename that is undone, after ``put_back`` returns what followed the table: its step is cleared where the
    source still resolves, and left to the catalog where a backend call may have landed. Logged, never raised over the
    failure that made the rename compensate."""
    if put_back is not None:
        try:
            put_back()
        except Exception as exc:
            log.error("rename_parent_not_put_back", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]}, exc_info=True)
    table_claims.put_back(move.ns, move.database, move.marked)


def _arrive(move: _Move, put_back: Callable[[], None] | None, *, reparent: Reparent | None, admitted: Callable[[], None] | None) -> None:
    """The table's arrival under its registered destination: ``admitted`` asked first, the rename undone where it raises,
    then where it inherits from named there (:class:`Reparent`)."""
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
            # The rename has happened, so nothing is raised over it: what the arrival left unwritten is logged.
            log.error("rename_arrival_not_settled", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]}, exc_info=True)


def _undo_arrival(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Undo a rename whose destination is registered and refused: recorded as undoing on the table's row first, then the
    destination deregistered, the source registered again and the rename withdrawn. A backend call that fails leaves the
    rename owed for the catalog's timer, which undoes it as the record says and never finishes it under the name that
    refused it. Where the step is no longer this request's, the timer took it over and settles it on what ``__manifest``
    shows, so nothing is undone here. Logged, never raised over the refusal."""
    try:
        owed = table_claims.record(move.database, move.marked, move.detail.model_copy(update={"undoing": True}).model_dump())
    except LanceNamespaceError as exc:
        # The database did not answer: the undo goes on, a backend failure as well leaving the step to the timer unrecorded.
        log.error("rename_undoing_not_recorded", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]})
    else:
        if not owed:
            log.warning("rename_settled_by_the_catalog", extra={"source": move.source_id, "destination": move.dest_id})
            return
    try:
        move.ns.deregister_table(DeregisterTableRequest(id=move.new_segments))
        move.ns.register_table(RegisterTableRequest(id=move.segments, location=move.location))
    except Exception as exc:
        log.error("rename_refused_arrival_not_undone", extra={"source": move.source_id, "destination": move.dest_id, "error": str(exc)[:300]}, exc_info=True)
        table_claims.leave_to_the_catalog(move.database, move.marked)
        return
    _withdraw(move, put_back)


def _register_destination(move: _Move, put_back: Callable[[], None] | None) -> None:
    """Register the deregistered table under its new name; one that fails registers the source again and withdraws,
    unless the destination may have landed: then the rename stays owed, for the catalog to finish."""
    try:
        move.ns.register_table(RegisterTableRequest(id=move.new_segments, location=move.location))
    except Exception:
        # A register that raised may have committed before its answer was lost, and the source registered again beside it
        # would leave two names on one location. Only one known not to have landed is compensated here.
        if table_claims.resolves_at(move.ns, move.new_segments, move.marked.path) is not False:
            table_claims.leave_to_the_catalog(move.database, move.marked)
            raise
        # COMPENSATE, or a rename that trips on its destination leaves the table reachable by NO id: bytes intact and
        # invisible. The same call at the same location the source already had, and the rename withdrawn with it.
        try:
            move.ns.register_table(RegisterTableRequest(id=move.segments, location=move.location))
        except Exception as restore:
            # The source is unreachable and the rename stays owed on the row: the catalog's timer registers one of the
            # two names at the location the row holds.
            log.error("rename_source_pointer_lost", extra={"source": move.source_id, "location": move.location, "error": str(restore)}, exc_info=restore)
            table_claims.leave_to_the_catalog(move.database, move.marked)
        else:
            _withdraw(move, put_back)
        raise
