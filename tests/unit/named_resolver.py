"""A resolver whose every name holds an object with a uuid derived from the name, for a test that drives an authorization
seam of the catalog directly rather than through a request.

Through a request the catalog resolves each name once (``catalog.api.dependencies.Resolver``) through the namespace
connection it routes to. A test whose claim is about which relation is asked, not about the resolution, passes this
one: ``uuid_of`` names the uuid it answers, so an assertion can say which object a check reached, and ``absent`` names
the names that hold no object. A test driving a door through a request passes ``tables`` as well: the door acts on the
location its table's resolution read ([[LH-530]]), so that resolution is the one the test's own backend describes.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import override

from fastapi import Request
from lance_namespace import LanceNamespace

from catalog.api.dependencies import Resolver
from catalog.core.config import Settings
from catalog.services.table_claims import ResolvedTable
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.trash import TrashRecord


def uuid_of(kind: str, segments: list[str]) -> str:
    """The uuid :class:`NamedResolver` answers for ``kind`` ``segments``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{kind}:{'$'.join(segments)}"))


class NamedResolver(Resolver):
    """Every name but ``absent`` holds an object, ``<kind>:<uuid_of(kind, segments)>``, and the trash holds one record
    for each name in ``in_trash``, under the same uuid; no store is read. Every public method is answered here, so
    nothing inherited reads the request or settings a real resolver is built with. A door driven through a request
    passes ``request``, whose app holds the catalog's database a create's cascade check reads."""

    def __init__(
        self,
        absent: frozenset[tuple[str, ...]] = frozenset(),
        in_trash: frozenset[tuple[str, ...]] = frozenset(),
        tables: Callable[[list[str]], ResolvedTable] | None = None,
        request: Request | None = None,
    ) -> None:
        self._request = request if request is not None else Request({"type": "http"})
        self._absent = absent
        self._in_trash = in_trash
        self._table_answer = tables
        self._admitted_trash: dict[tuple[str, tuple[str, ...]], list[TrashRecord]] = {}

    @override
    async def require_active_warehouse(self, warehouse_id: str) -> None:
        del warehouse_id

    @override
    async def table(self, segments: list[str], *, ns: LanceNamespace | None = None) -> ResolvedTable:
        if self._table_answer is not None:
            return self._table_answer(segments)
        return (
            ResolvedTable(segments=segments)
            if tuple(segments) in self._absent
            else ResolvedTable(segments=segments, location=f"memory://{uuid_of('table', segments)}")
        )

    @override
    async def table_now(self, segments: list[str]) -> ResolvedTable:
        return await self.table(segments)

    @override
    async def namespace_properties(self, segments: list[str], *, ns: LanceNamespace | None = None) -> dict[str, str] | None:
        return None if tuple(segments) in self._absent else {UUID_PROPERTY: uuid_of("namespace", segments)}

    @override
    async def object(self, kind: str, segments: list[str]) -> str | None:
        if tuple(segments) in self._absent:
            return None
        return f"{kind}:{uuid_of(kind, segments)}"

    @override
    async def trashed(self, kind: str, segments: list[str]) -> list[TrashRecord]:
        if tuple(segments) not in self._in_trash:
            return []
        now = datetime.now(UTC)
        trashed = "namespace" if kind == "namespace" else "table"
        return [TrashRecord(kind=trashed, id="$".join(segments), uuid=uuid_of(kind, segments), dropped_at=now, deadline=now + timedelta(days=7), read_at=now)]

    @override
    def admit_trashed(self, kind: str, segments: list[str], records: list[TrashRecord]) -> None:
        self._admitted_trash[(kind, tuple(segments))] = records

    @override
    async def admitted_trash(self, kind: str, segments: list[str]) -> list[TrashRecord]:
        return self._admitted_trash.get((kind, tuple(segments)), await self.trashed(kind, segments))


def door_resolver(settings: Settings) -> Resolver:
    """The catalog's own resolver for a request no router resolved a name for, for a test that calls a door directly:
    the door reads each name once, through the connection it hands the resolver."""
    return Resolver(Request({"type": "http"}), settings)
