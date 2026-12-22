"""Lists the grants inside a project, a warehouse or a namespace.

Which scope an object is in comes from its current name in the catalog's records, since a tuple names a table or
namespace by its uuid. An object in the trash keeps its grants, and is listed under the name it was dropped with. A grant
whose object is gone is in no scope.

A read that fails always raises: a listing that is silently short would say that nobody holds a grant.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Final
from uuid import UUID

from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel import col, select

from catalog.core.config import CatalogStore, shared_lance_session
from catalog.core.identifiers import is_spelled_as_a_uuid
from catalog.schemas import GrantKind, ScopedGrant, TrashedObject
from catalog.services import roles, warehouses
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import namespace_index, table_rows, trash
from lakehouse.records.governed_objects import GovernedObjectRow
from lakehouse.records.trash import TrashRecord


__all__ = [
    "GRANT_KINDS",
    "HELD_BY_NOBODY",
    "Named",
    "Reading",
    "Scope",
    "for_namespace",
    "for_project",
    "for_warehouse",
    "grants",
    "named_in",
    "objects_in",
    "page_of",
    "require_grantable",
    "tuples_on",
]


#: Every kind of object a scope holds, in the order a listing names them.
GRANT_KINDS: Final[tuple[GrantKind, ...]] = ("project", "role", "warehouse", "namespace", "table")

#: Relations whose tuples name no holder: the catalog's bookkeeping, and `managed_access`, a container's switch, which is
#: stored as tuples naming every user and every role.
HELD_BY_NOBODY: Final = frozenset({"managed_access", *fga_reads.BOOKKEEPING_RELATIONS})

#: Those, and the relations that record the hierarchy. None of them is a grant.
_STRUCTURAL: Final = frozenset({"parent", "child", "project", *HELD_BY_NOBODY})

#: How many objects' tuples one page reads at once.
_READ_TOGETHER: Final = 20

_FIRST_INSTANT: Final = datetime(1, 1, 1, tzinfo=UTC)
_LAST_INSTANT: Final = datetime(9999, 12, 31, 23, 59, 59, 999_999, tzinfo=UTC)

#: The units of a Go duration such as `1h30m`, in seconds. Go accepts a `u` and either Unicode mu for microseconds.
_SECONDS: Final = frozendict({"ns": 1e-9, "us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600})
_DURATION_PART: Final = re.compile(rf"([\d.]+)({'|'.join(sorted(_SECONDS, key=len, reverse=True))})")


class Scope(BaseModel):
    """The part of the hierarchy a listing covers."""

    model_config = ConfigDict(frozen=True)

    #: The kinds of object that can be in the scope.
    kinds: tuple[GrantKind, ...]
    #: The scope's own objects, such as a project's roles and warehouses, with their names.
    own: dict[str, str]
    #: The names below which every table and namespace is in the scope.
    under: tuple[str, ...]
    #: The warehouses whose namespace indexes must be read.
    warehouses: tuple[str, ...]


async def for_project(database: Database, project: str) -> Scope:
    """The project, its roles, its warehouses, and everything in them.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        held = (await warehouses.warehouses_of(session, [project])).get(project, [])
        its_roles = await roles.list_roles(session, project)
    ids = tuple(record.id for record in held)
    own = {fga_ids.project_object(project): project, **{roles.role_object(role.id): role.name for role in its_roles}}
    own |= {fga_ids.warehouse_object(warehouse): warehouse for warehouse in ids}
    return Scope(kinds=GRANT_KINDS, own=own, under=ids, warehouses=ids)


def for_warehouse(warehouse: str) -> Scope:
    """The warehouse, and every table and namespace in it."""
    own = {fga_ids.warehouse_object(warehouse): warehouse}
    return Scope(kinds=("warehouse", "namespace", "table"), own=own, under=(warehouse,), warehouses=(warehouse,))


def for_namespace(obj: str, name: str) -> Scope:
    """The namespace, whose object is `obj`, and every table and namespace beneath it."""
    return Scope(kinds=("namespace", "table"), own={obj: name}, under=(name,), warehouses=(name.partition(CATALOG_DELIMITER)[0],))


def _kind_of(obj: str) -> GrantKind | None:
    kind = obj.partition(":")[0]
    return next((each for each in GRANT_KINDS if each == kind), None)


def require_grantable(scope: Scope, relation: str | None, kind: GrantKind | None) -> None:
    """Refuse to narrow the listing of a scope to a `relation` nobody can be granted on a `kind` in it, or on any.

    That listing would be empty, which reads as nobody holding it. `None` narrows to nothing.

    Raises:
        InvalidInputError: The scope holds no such kind, or the model defines no such relation there, or defines it as
            derived or as no grant.
    """
    if relation is None:
        return
    kinds = tuple(each for each in scope.kinds if kind in (None, each))
    if not kinds:
        raise InvalidInputError(f"no {relation!r} on a {kind} is listed here: this lists only the grants on a {' or a '.join(scope.kinds)}")
    if relation in _STRUCTURAL or not any(fga_model.type_restrictions(each, relation) for each in kinds):
        raise InvalidInputError(f"{relation!r} is not a relation that is granted on a {' or a '.join(kinds)}")


def _beneath(scope: Scope, name: str) -> bool:
    return any(name.startswith(f"{prefix}{CATALOG_DELIMITER}") for prefix in scope.under)


class Reading(BaseModel):
    """Where the names of a scope's objects are read from."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    settings: SkipValidation[CatalogStore]
    #: Answers a warehouse's root, or `None`.
    roots: SkipValidation[Callable[[str], Awaitable[str | None]]]


class Named(BaseModel):
    """An object's name, and its trash entry where it was dropped."""

    model_config = ConfigDict(frozen=True)

    name: str
    trashed: TrashedObject | None = None


async def named_in(reading: Reading, scope: Scope, objects: Collection[str]) -> dict[str, Named]:
    """The names of those of `objects` that are in the scope.

    Raises:
        ServiceUnavailableError: The catalog's database, or the store holding a root's index, did not answer.
    """
    named = {obj: Named(name=scope.own[obj]) for obj in objects if obj in scope.own}
    # A tuple may name an object by something that is not a uuid.
    uuids = {uuid for obj in objects if obj not in named and _kind_of(obj) in ("table", "namespace") and is_spelled_as_a_uuid(uuid := obj.partition(":")[2])}
    if uuids:
        async with reading.database.reading() as session:
            rows = await table_rows.of_uuids(session, uuids)
            kept = await trash.of_uuids(session, {UUID(uuid) for uuid in uuids})
        named |= {fga_ids.table_object(uuid): Named(name=row.name) for uuid, row in rows.items() if not row.dropped and _beneath(scope, row.name)}
        named |= _trashed_in(scope, kept)
    if any(_kind_of(obj) == "namespace" and obj not in named for obj in objects):
        recorded = await _namespaces_in(reading, scope)
        named |= {obj: recorded[obj] for obj in objects if obj in recorded and obj not in named}
    return named


def _trashed_in(scope: Scope, records: Iterable[TrashRecord]) -> dict[str, Named]:
    return {
        fga_ids.object_of(record.kind, record.uuid): Named(name=record.id, trashed=TrashedObject(uuid=record.uuid, expires_at=record.deadline))
        for record in records
        if _beneath(scope, record.id)
    }


async def _namespaces_in(reading: Reading, scope: Scope) -> dict[str, Named]:
    """The namespaces beneath the scope, read from its warehouses' indexes."""
    found = [root for warehouse in scope.warehouses if (root := await reading.roots(warehouse)) is not None]
    storage_options = reading.settings.storage_options()
    try:
        recorded = await run_in_threadpool(partial(namespace_index.recorded_namespaces, found, storage_options, session=shared_lance_session()))
    except (OSError, ValueError, RuntimeError) as exc:
        raise ServiceUnavailableError(f"a namespace index of {', '.join(scope.warehouses)} could not be read") from exc
    return {fga_ids.namespace_object(uuid): Named(name=name) for uuid, name in recorded.by_uuid.items() if _beneath(scope, name)}


def grants(tuples: Iterable[fga_reads.StoredTuple], names: dict[str, Named]) -> list[ScopedGrant]:
    """The grants among `tuples` on the objects in `names`, ordered by object. A tuple that is no grant is left out."""
    return sorted(
        (
            ScopedGrant(
                kind=kind,
                object=t.object,
                name=names[t.object].name,
                trashed=names[t.object].trashed,
                user=t.user,
                relation=t.relation,
                since=t.since,
                expires_at=end_of(t),
            )
            for t in tuples
            if t.relation not in _STRUCTURAL and t.user and t.object in names and (kind := _kind_of(t.object)) is not None
        ),
        key=lambda grant: (grant.object, grant.relation, grant.user),
    )


def end_of(held: fga_writes.ClientTuple) -> datetime | None:
    """When a time-limited grant ends, or `None` for one with no limit.

    OpenFGA accepts an end outside the years a `datetime` can hold. The nearest instant it can hold is returned then.
    """
    if held.condition is None:
        return None
    # OpenFGA has checked both when the tuple was written: an RFC 3339 time and a Go duration.
    window = held.condition.context
    granted, spelled = datetime.fromisoformat(window["grant_time"]), window["grant_duration"]
    seconds = sum(float(count) * _SECONDS[unit] for count, unit in _DURATION_PART.findall(spelled))
    lasting = timedelta(seconds=-seconds if spelled.startswith("-") else seconds)
    try:
        return granted.astimezone(UTC) + lasting
    except OverflowError:
        return _FIRST_INSTANT if granted.year < _LAST_INSTANT.year // 2 else _LAST_INSTANT


async def objects_in(reading: Reading, scope: Scope, *, kind: GrantKind | None) -> dict[str, Named]:
    """Every object in the scope with its name, sorted, or only those of `kind`.

    Raises:
        ServiceUnavailableError: The catalog's database, or the store holding a root's index, did not answer.
    """
    objects = {obj: Named(name=name) for obj, name in scope.own.items()}
    if kind in (None, "table", "namespace") and scope.under:
        async with reading.database.reading() as session:
            for prefix in scope.under:
                objects |= _trashed_in(scope, await trash.under(session, prefix))
                beneath = select(GovernedObjectRow.object_uuid, GovernedObjectRow.name).where(
                    col(GovernedObjectRow.kind) == "table",
                    col(GovernedObjectRow.dropped_at).is_(None),
                    col(GovernedObjectRow.name).startswith(f"{prefix}{CATALOG_DELIMITER}", autoescape=True),
                )
                objects |= {fga_ids.table_object(str(uuid)): Named(name=name) for uuid, name in (await session.exec(beneath)).all() if name is not None}
    if kind in (None, "namespace") and scope.under:
        objects |= await _namespaces_in(reading, scope)
    return {obj: objects[obj] for obj in sorted(objects) if kind is None or _kind_of(obj) == kind}


async def page_of(
    objects: Sequence[str],
    grants_of: Callable[[Sequence[str]], Awaitable[list[ScopedGrant]]],
    *,
    after: str | None,
    limit: int,
) -> tuple[list[ScopedGrant], str | None]:
    """One page of the grants on `objects`, and the object the next page starts after.

    A page reads at most `limit` objects and never splits the grants of one object. So it can hold fewer than `limit`
    grants while there are more pages, and also more than `limit`.

    Args:
        objects: The objects, sorted. Leave out those the reader may not see, since the returned token names one.
        grants_of: Answers the grants on a batch of objects, ordered by object.
        after: The object the previous page ended with, or `None`.
        limit: The size of a page.

    Returns:
        The grants, and `None` in place of an object once every object was read.
    """
    start = 0 if after is None else next((index for index, obj in enumerate(objects) if obj > after), len(objects))
    page: list[ScopedGrant] = []
    read = start
    while read < len(objects) and read - start < limit and len(page) < limit:
        batch = objects[read : min(read + _READ_TOGETHER, start + limit, len(objects))]
        found = await grants_of(batch)
        for obj in batch:
            page.extend(grant for grant in found if grant.object == obj)
            read += 1
            if len(page) >= limit:
                break
    return page, objects[read - 1] if read < len(objects) else None


async def tuples_on(client: OpenFgaClient, objects: Sequence[str]) -> list[fga_reads.StoredTuple]:
    """Every tuple on each of `objects`, read concurrently.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    read = await asyncio.gather(*(fga_reads.read_object_tuples(client, obj) for obj in objects))
    return [t for tuples in read for t in tuples]
