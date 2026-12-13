"""The uuids an event names a table or namespace by beside its name (ADR 0173 §10, [[LH-522]]).

A table's uuid is in its location's claim, a namespace's in its own ``rask.uuid`` property (ADR 0173 §6). An event is
announced after the door's act, so the table is read through the location that act touched whenever the door knows
it: a rename or a re-create landing between the act and the announcement moves the name and leaves the location, so
the event still names the table it was about. Best-effort, as the announcement is: a uuid that cannot be read is
``None``, and the event carries the name alone.

A door or a walk that acts on a namespace by name is held to the uuid it identified it by
(:func:`require_standing_as_identified`), which refuses rather than answer best-effort.
"""

import logging
from functools import partial
from typing import ClassVar, Literal

from lance_namespace import (
    ConcurrentModificationError,
    DescribeNamespaceRequest,
    DescribeTableRequest,
    ErrorCode,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceNotFoundError,
)

from catalog.core import native
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.naming import uuid_of
from lakehouse.process.supervision import is_fault
from lakehouse.records import table_rows


log = logging.getLogger(__name__)


class UnidentifiedObjectError(LanceNamespaceError):
    """A table or namespace that records no uuid, so no grant and no record kept for it can be read (ADR 0173 §6, §8).

    Raised as one of its two kinds, each answering its own spec code; a caller that treats both alike catches this one. A
    listing leaves such an object out rather than fail for every caller. ``location`` is the table's, where its claim is.
    """

    kind: ClassVar[Literal["table", "namespace"]]

    def __init__(self, segments: list[str], *, location: str | None = None) -> None:
        self.segments = list(segments)
        self.location = location
        super().__init__(f"{self.kind} {segments} carries no uuid, so nothing kept for it can be read")


class UnidentifiedTableError(UnidentifiedObjectError):
    """A table whose location no row holds: the spec's 19 ``InvalidTableState`` (409) at every door that acts on it.

    The state is one the catalog knows and names a way out of, not a fault of the server: a schema revision that removed
    the catalog's records leaves such a table (ADR 0230 §13), and its deregister by the estate admin ([[LH-534]]) or a
    cascade of its namespace or warehouse ends it.
    """

    code = ErrorCode.INVALID_TABLE_STATE
    kind = "table"


class UnidentifiedNamespaceError(UnidentifiedObjectError):
    """A namespace with no ``rask.uuid``: the spec's 18 ``Internal`` (500). Both create doors stamp the uuid and no door
    removes it, so such a namespace breaks an invariant the catalog keeps, and nothing in the catalog names a way out."""

    code = ErrorCode.INTERNAL
    kind = "namespace"


def namespace_properties(ns: LanceNamespace, segments: list[str]) -> dict[str, str] | None:
    """The properties of the namespace ``segments`` names, or ``None`` when no namespace has that name."""
    try:
        described = native.call(ns, "describe_namespace", DescribeNamespaceRequest(id=segments))
    except NamespaceNotFoundError:
        return None
    return dict(described.properties or {})


def recorded_namespace_uuid(properties: dict[str, str], segments: list[str]) -> str:
    """The uuid the namespace ``segments`` records in its ``properties``.

    Raises:
        UnidentifiedNamespaceError: The namespace carries no uuid, which no door leaves.
    """
    uuid = uuid_of(properties)
    if uuid is None:
        log.error("namespace_uuid_unrecorded", extra={"namespace": segments})
        raise UnidentifiedNamespaceError(segments)
    return uuid


def resolve_namespace_uuid(ns: LanceNamespace, segments: list[str]) -> str | None:
    """The uuid of the namespace ``segments`` names, or ``None`` when no namespace has that name.

    Raises:
        UnidentifiedNamespaceError: The namespace carries no uuid, which no door leaves.
    """
    properties = namespace_properties(ns, segments)
    return None if properties is None else recorded_namespace_uuid(properties, segments)


def require_namespace_uuid(ns: LanceNamespace, segments: list[str]) -> str:
    """The uuid of the namespace ``segments`` names, for a door that reads or writes a record kept for it (ADR 0173 §8).

    Raises:
        NamespaceNotFoundError: No such namespace.
        UnidentifiedNamespaceError: The namespace carries no uuid, which no door leaves.
    """
    uuid = resolve_namespace_uuid(ns, segments)
    if uuid is None:
        raise NamespaceNotFoundError(f"namespace not found: {segments}")
    return uuid


def table_uuid(ns: LanceNamespace, database: Database, segments: list[str], *, location: str | None = None) -> str | None:
    """The uuid of the table whose row holds ``location``, else the location ``segments`` names now; ``None`` when
    neither reads. Blocking. A door that ends a table names its uuid itself, which no row holds after the ending."""
    try:
        if location is None:
            location = native.call(ns, "describe_table", DescribeTableRequest(id=segments, check_declared=True)).location or None
        held = database.read_blocking(partial(table_rows.at_path, location=location)) if location else None
    except BaseException as exc:  # noqa: BLE001 — an event is announced without what it cannot read, a native panic too
        if not is_fault(exc):
            raise
        log.info("event_table_uuid_unread", extra={"table": segments, "error": str(exc)[:300]})
        return None
    return held.uuid if held is not None else None


def require_standing_as_identified(segments: list[str], *, identified: str, standing: str | None) -> None:
    """Refuse unless the uuid its caller has just read for the namespace ``segments`` (``standing``) is the one it was
    identified by: for a door acting on a namespace by name, and a walk that describes each namespace before it drops it.

    Raises:
        ConcurrentModificationError: ``standing`` is not ``identified``.
    """
    if standing != identified:
        name = fga_ids.canonical_object_id(segments)
        log.warning("door_refused_namespace_changed", extra={"object": name, "identified": identified, "standing": standing})
        raise ConcurrentModificationError(f"namespace {name} was dropped or replaced while this request acted on it; retry")
