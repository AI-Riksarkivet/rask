"""A resolver that finds an object for every name without reading a store, for tests of which right a call checks."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import override

from fastapi import Request
from lance_namespace import LanceNamespace

from catalog.api.dependencies import Resolver
from catalog.core.config import Settings, get_settings
from catalog.services.table_claims import ResolvedTable
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashRecord


def uuid_of(kind: str, segments: list[str]) -> str:
    """The uuid `NamedResolver` answers for this name. The same name always gets the same one."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{kind}:{'$'.join(segments)}"))


class NamedResolver(Resolver):
    """Every name stands for the object `<kind>:<uuid_of(kind, segments)>`.

    It overrides every public method of `Resolver` a tested call reaches, since most tests have no request to read.

    Args:
        absent: Names that hold nothing.
        in_trash: Names with one dropped object in the trash, under the same uuid.
        tables: What a table's name resolves to. A test that calls a door over HTTP passes it, because the door then
            works on the location it is given.
        request: The request of such a test. Creating something reads the catalog's database from its app.
    """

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
        self._settled: dict[str, TableRow] = {}
        self._answers: dict[tuple[str, str], bool] = {}

    @property
    @override
    def settings(self) -> Settings:
        return get_settings()

    @property
    @override
    def wanted_uuid(self) -> str | None:
        return None

    @override
    async def role_project(self, role_id: str) -> str | None:
        """No role has a row, as no name has a store behind it."""
        del role_id
        return None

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
    def hide_namespace(self, segments: list[str]) -> None:
        self._absent |= {tuple(segments)}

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
    """The catalog's own resolver, for a test that calls a door's function without a request."""
    return Resolver(Request({"type": "http"}), settings)
