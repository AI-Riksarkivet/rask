"""The grants that lie inside a project, a warehouse or a namespace, named as each object is named now.

A grant is a tuple on an object (ADR 0173 §8: a table or namespace by its uuid, anything else by its id). Whether it
lies inside a scope is read off the catalog's own records, never off the tuple: a project holds its own object, its
roles and its warehouses, and every table and namespace whose name lies in one of them; a warehouse holds itself and
every table and namespace named in it; a namespace holds itself and every table and namespace named beneath it. A
table is named by its row in the catalog's database (a table in the trash is in no scope), a namespace by the index of
its warehouse's root, so a rename moves a grant with its object and a grant whose object is gone lies in no scope.

Every read here fails closed: a store or database that does not answer raises, so a listing is never short by an
unread record and read as "nobody holds anything there".
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel import col, select

from catalog.core.config import CatalogStore, shared_lance_session
from catalog.schemas import GrantKind, ScopedGrant
from catalog.services import roles, warehouses
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import namespace_index, table_rows
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = ["GRANT_KINDS", "Reading", "Scope", "for_namespace", "for_project", "for_warehouse", "grants", "named_in", "objects_in", "page_of", "tuples_on"]


#: Every kind of object a scope holds, in the order a listing names them.
GRANT_KINDS: Final[tuple[GrantKind, ...]] = ("project", "role", "warehouse", "namespace", "table")

#: Relations that hold the hierarchy or the catalog's bookkeeping, never a grant to anybody.
_STRUCTURAL: Final = frozenset({"parent", "child", "project", *fga_reads.BOOKKEEPING_RELATIONS})

#: How many objects' tuples one page reads at once.
_READ_TOGETHER: Final = 20


class Scope(BaseModel):
    """Where a listing's grants lie: the objects it holds by name, and the names its tables and namespaces lie under."""

    model_config = ConfigDict(frozen=True)

    #: The objects the scope holds outright, each with its name.
    own: dict[str, str]
    #: A table or namespace lies in the scope where its name begins with one of these and the delimiter.
    under: tuple[str, ...]
    #: The warehouses whose roots name the scope's namespaces.
    warehouses: tuple[str, ...]


async def for_project(database: Database, project: str) -> Scope:
    """A project's scope: the project, its roles, the warehouses that stand in it, and everything named in them.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        held = (await warehouses.warehouses_of(session, [project])).get(project, [])
        its_roles = await roles.list_roles(session, project)
    ids = tuple(record.id for record in held)
    own = {fga_ids.project_object(project): project, **{roles.role_object(role.id): role.name for role in its_roles}}
    own |= {fga_ids.warehouse_object(warehouse): warehouse for warehouse in ids}
    return Scope(own=own, under=ids, warehouses=ids)


def for_warehouse(warehouse: str) -> Scope:
    """A warehouse's scope: itself and every table and namespace named in it."""
    return Scope(own={fga_ids.warehouse_object(warehouse): warehouse}, under=(warehouse,), warehouses=(warehouse,))


def for_namespace(obj: str, name: str) -> Scope:
    """A namespace's scope: ``obj``, the namespace its name ``name`` resolved to, and every table and namespace beneath."""
    return Scope(own={obj: name}, under=(name,), warehouses=(name.partition(CATALOG_DELIMITER)[0],))


def _kind_of(obj: str) -> GrantKind | None:
    kind = obj.partition(":")[0]
    return next((each for each in GRANT_KINDS if each == kind), None)


def _beneath(scope: Scope, name: str) -> bool:
    return any(name.startswith(f"{prefix}{CATALOG_DELIMITER}") for prefix in scope.under)


class Reading(BaseModel):
    """What a scope's objects are named from: the catalog's database, its store, and the root each warehouse is served
    from (``roots``)."""

    # `arbitrary_types_allowed`: the database, the settings and the request's resolution are live collaborators.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    settings: SkipValidation[CatalogStore]
    roots: SkipValidation[Callable[[str], Awaitable[str | None]]]


async def named_in(reading: Reading, scope: Scope, objects: Collection[str]) -> dict[str, str]:
    """The name each of ``objects`` holds now, for those that lie in ``scope``.

    Raises:
        ServiceUnavailableError: The catalog's database, or the store holding a root's index, did not answer.
    """
    named = {obj: scope.own[obj] for obj in objects if obj in scope.own}
    tables = {obj.partition(":")[2] for obj in objects if _kind_of(obj) == "table" and obj not in named}
    if tables:
        async with reading.database.reading() as session:
            rows = await table_rows.of_uuids(session, tables)
        named |= {fga_ids.table_object(uuid): row.name for uuid, row in rows.items() if not row.dropped and _beneath(scope, row.name)}
    if any(_kind_of(obj) == "namespace" and obj not in named for obj in objects):
        recorded = await _namespaces_in(reading, scope)
        named |= {obj: recorded[obj] for obj in objects if obj in recorded and obj not in named}
    return named


async def _namespaces_in(reading: Reading, scope: Scope) -> dict[str, str]:
    """Each namespace the scope's warehouses' indexes record beneath the scope, by its object.

    Raises:
        ServiceUnavailableError: The store holding an index did not answer, or its index could not be read.
    """
    found = [root for warehouse in scope.warehouses if (root := await reading.roots(warehouse)) is not None]
    storage_options = reading.settings.storage_options()
    try:
        recorded = await run_in_threadpool(partial(namespace_index.recorded_namespaces, found, storage_options, session=shared_lance_session()))
    except (OSError, ValueError, RuntimeError) as exc:
        raise ServiceUnavailableError(f"a namespace index of {', '.join(scope.warehouses)} could not be read") from exc
    return {fga_ids.namespace_object(uuid): name for uuid, name in recorded.by_uuid.items() if _beneath(scope, name)}


def grants(tuples: Iterable[fga_writes.ClientTuple], names: dict[str, str]) -> list[ScopedGrant]:
    """The grants among ``tuples`` on the objects ``names`` names (:func:`named_in`, :func:`objects_in`), each under the
    name it holds now, ordered by object; a structural or bookkeeping tuple is no grant."""
    return sorted(
        (
            ScopedGrant(kind=kind, object=t.object, name=names[t.object], user=t.user, relation=t.relation)
            for t in tuples
            if t.relation not in _STRUCTURAL and t.user and t.object in names and (kind := _kind_of(t.object)) is not None
        ),
        key=lambda grant: (grant.object, grant.relation, grant.user),
    )


async def objects_in(reading: Reading, scope: Scope, *, kind: GrantKind | None) -> dict[str, str]:
    """Every object ``scope`` holds (of ``kind``, where it names one), each with its name, in object order: what a listing
    of every grant there reads.

    Raises:
        ServiceUnavailableError: The catalog's database, or the store holding a root's index, did not answer.
    """
    objects = dict(scope.own)
    if kind in (None, "table") and scope.under:
        async with reading.database.reading() as session:
            for prefix in scope.under:
                beneath = select(GovernedObjectRow.object_uuid, GovernedObjectRow.name).where(
                    col(GovernedObjectRow.kind) == "table",
                    col(GovernedObjectRow.dropped_at).is_(None),
                    col(GovernedObjectRow.name).startswith(f"{prefix}{CATALOG_DELIMITER}", autoescape=True),
                )
                objects |= {fga_ids.table_object(str(uuid)): name for uuid, name in (await session.exec(beneath)).all() if name is not None}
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
    """A page of the grants on ``objects`` (sorted), resuming after the object ``after``, and the object the next page
    resumes after; ``None`` once every object was read.

    A page reads at most ``limit`` objects and ends at an object's last grant once it holds ``limit`` grants, so it may
    hold fewer than ``limit`` grants while a token remains, and never splits one object's grants across two pages. The
    token names an object of ``objects``, so a caller judges which objects it may be shown before it pages, never
    after. ``grants_of`` answers the grants on a batch of objects, ordered by object.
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


async def tuples_on(client: OpenFgaClient, objects: Sequence[str]) -> list[fga_writes.ClientTuple]:
    """Every tuple on each of ``objects``, the objects read together.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    read = await asyncio.gather(*(fga_reads.read_object_tuples(client, obj) for obj in objects))
    return [t for tuples in read for t in tuples]
