"""Reads the uuid of a table, from the row that holds its location, and of a namespace, from its `rask.uuid` property."""

import logging
from functools import partial
from typing import ClassVar, Literal

from lance_namespace import (
    ConcurrentModificationError,
    DescribeNamespaceRequest,
    DescribeTableRequest,
    DescribeTableResponse,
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
    """A table or namespace that records no uuid, so no grant and no record kept for it can be read.

    Raise one of the two subclasses, each of which answers its own spec code.
    """

    kind: ClassVar[Literal["table", "namespace"]]

    def __init__(self, segments: list[str], *, location: str | None = None) -> None:
        self.segments = list(segments)
        self.location = location
        super().__init__(f"{self.kind} {segments} carries no uuid, so nothing kept for it can be read")


class UnidentifiedTableError(UnidentifiedObjectError):
    """A table whose location no row holds: the spec's code 19, `InvalidTableState` (409).

    The estate admin's deregister, or a cascade of its namespace or warehouse, removes such a table.
    """

    code = ErrorCode.INVALID_TABLE_STATE
    kind = "table"


class UnidentifiedNamespaceError(UnidentifiedObjectError):
    """A namespace with no `rask.uuid`: the spec's code 18, `Internal` (500), since every create stamps one."""

    code = ErrorCode.INTERNAL
    kind = "namespace"


def namespace_properties(ns: LanceNamespace, segments: list[str]) -> dict[str, str] | None:
    """The properties of the namespace `segments`, or `None` when there is none of that name."""
    try:
        described = native.call(ns, "describe_namespace", DescribeNamespaceRequest(id=segments))
    except NamespaceNotFoundError:
        return None
    return dict(described.properties or {})


def recorded_namespace_uuid(properties: dict[str, str], segments: list[str]) -> str:
    """The uuid in the `properties` of the namespace `segments`.

    Raises:
        UnidentifiedNamespaceError: The namespace carries no uuid.
    """
    uuid = uuid_of(properties)
    if uuid is None:
        log.error("namespace_uuid_unrecorded", extra={"namespace": segments})
        raise UnidentifiedNamespaceError(segments)
    return uuid


def resolve_namespace_uuid(ns: LanceNamespace, segments: list[str]) -> str | None:
    """The uuid of the namespace `segments`, or `None` when there is none of that name.

    Raises:
        UnidentifiedNamespaceError: The namespace carries no uuid.
    """
    properties = namespace_properties(ns, segments)
    return None if properties is None else recorded_namespace_uuid(properties, segments)


def require_namespace_uuid(ns: LanceNamespace, segments: list[str]) -> str:
    """The uuid of the namespace `segments`.

    Raises:
        NamespaceNotFoundError: No such namespace.
        UnidentifiedNamespaceError: The namespace carries no uuid.
    """
    uuid = resolve_namespace_uuid(ns, segments)
    if uuid is None:
        raise NamespaceNotFoundError(f"namespace not found: {segments}")
    return uuid


def table_uuid(ns: LanceNamespace, database: Database, segments: list[str], *, location: str | None = None) -> str | None:
    """The uuid an event names a table by, or `None` when it cannot be read. Never raises for a failed read. Blocking.

    Pass the `location` the door acted on when it is known: a rename or a new create may have moved the name since. Read
    the uuid before ending a table, since no row holds it afterwards.
    """
    try:
        if location is None:
            described = DescribeTableResponse.model_validate(native.call(ns, "describe_table", DescribeTableRequest(id=segments, check_declared=True)))
            location = described.location or None
        held = database.read_blocking(partial(table_rows.at_path, location=location)) if location else None
    except BaseException as exc:  # a native panic is a `BaseException`
        if not is_fault(exc):
            raise
        log.info("event_table_uuid_unread", extra={"table": segments, "error": str(exc)[:300]})
        return None
    return held.uuid if held is not None else None


def require_standing_as_identified(segments: list[str], *, identified: str, standing: str | None) -> None:
    """Refuse a namespace whose name now belongs to another one than the request identified.

    Args:
        segments: The namespace's name.
        identified: The uuid the request was authorized against.
        standing: The uuid just read under the name.

    Raises:
        ConcurrentModificationError: `standing` is not `identified`.
    """
    if standing != identified:
        name = fga_ids.canonical_object_id(segments)
        log.warning("door_refused_namespace_changed", extra={"object": name, "identified": identified, "standing": standing})
        raise ConcurrentModificationError(f"namespace {name} was dropped or replaced while this request acted on it; retry")
