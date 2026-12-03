"""A table's lineage, answered from the catalog's own provenance (ADR 0231): what it was written from, what was written
from it, and the run behind one of its versions.

Each door asks ``can_get_metadata`` on the table it names, through the router (``upstream``, ``downstream`` and
``provenance`` are metadata reads, `catalog.api.read_actions`). Every other table an answer names is judged on its own
uuid, in one batch: a table the caller may not see is left out with every link that touches it, and the answer says it is
incomplete; a table reached only through one is marked ``via_hidden``, so a reader draws a broken edge rather than a
table that floats, and learns nothing of the tables between (their uuids, names, or how many there are: such a table
carries no depth). A table is named by its location's claim while that claim records its uuid, as a rename leaves it, and
otherwise by the name it was last recorded under, as a table that no longer stands.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

import anyio
from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import TableVersionNotFoundError
from pydantic import BaseModel

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import DatabaseDep, ResolvedTableDep
from catalog.core import version_retention
from catalog.core.config import CatalogStore
from catalog.services import provenance, table_claims
from catalog.services.tables import versions
from lakehouse.governed import fga_ids


management_router = APIRouter(prefix="/management/v1/table", tags=["lineage"])

#: How far a walk goes when the caller names no depth, and the furthest it goes.
MAX_DEPTH = 20


class Direction(StrEnum):
    """Which way a lineage answer walks from its table."""

    UPSTREAM = "upstream"
    DOWNSTREAM = "downstream"


class LineageTable(BaseModel):
    """A table a walk reached: its uuid, its name now (or the name it was last recorded under, when it no longer stands),
    and how many links from the named table it lies, at the fewest; no depth for a table reached only through one the
    caller may not see, whose depth would count the hidden tables between."""

    uuid: str
    name: str
    standing: bool
    depth: int | None
    #: Whether every path the answer knows from the named table to this one runs through a table the caller may not
    #: see: the links it answers do not reach it, and nothing of the tables between is told (no uuid, name or count).
    via_hidden: bool = False


class LinkCommit(BaseModel):
    """The newest commit that declared a link: the ref and version it wrote, what it did, who made it and under which
    run, and the version and branch of the input it named."""

    ref: str | None = None
    version: int
    operation: str | None = None
    author: str | None = None
    committed_at: datetime
    run_id: str | None = None
    job_namespace: str | None = None
    job: str | None = None
    input_version: int | None = None
    input_branch: str | None = None


class LineageLink(BaseModel):
    """That ``output`` was written from ``input``, first declared at ``first_declared_at``; ``commit`` is ``None`` for a
    clone's link, which its registration confirmed and no version commit declares."""

    output: str
    input: str
    first_declared_at: datetime
    commit: LinkCommit | None = None


class TableLineage(BaseModel):
    """What a table was written from, or what was written from it, within ``depth`` links."""

    table: str
    uuid: str
    direction: Direction
    depth: int
    tables: list[LineageTable]
    links: list[LineageLink]
    #: False when a table was left out because the caller may not see it, or the walk stopped with more beyond.
    complete: bool


class ProvenanceInput(BaseModel):
    """A table a commit declared it read, at the version and on the branch it read."""

    uuid: str
    name: str
    standing: bool
    version: int
    branch: str | None = None


class VersionProvenance(BaseModel):
    """The commit behind one version of a table: what it did, who made it, under which run, and what it read."""

    table: str
    uuid: str
    version: int
    branch: str | None = None
    operation: str
    author: str | None = None
    committed_at: datetime
    run_id: str | None = None
    job_namespace: str | None = None
    job: str | None = None
    inputs: list[ProvenanceInput]
    #: False when an input was left out because the caller may not see it.
    complete: bool


class _Named(BaseModel):
    name: str
    standing: bool


#: How many claims one answer reads at once while it names the tables it shows.
_NAMING_AT_ONCE: Final = 8


async def _names_now(settings: CatalogStore, seen: dict[UUID, provenance.SeenTable], tables: Sequence[UUID]) -> dict[UUID, _Named]:
    """Each of ``tables`` named as its location's claim names it now, or by the name it was last recorded under where the
    claim no longer records it; each claim is read from the object store, at most :data:`_NAMING_AT_ONCE` at a time."""
    store = table_claims.claim_store(settings)
    gate = anyio.Semaphore(_NAMING_AT_ONCE)
    named: dict[UUID, _Named] = {}

    async def name(table: UUID) -> None:
        row = seen.get(table)
        recorded = row.name if row is not None else str(table)
        current = None
        if row is not None and row.location:
            async with gate:
                current = await run_in_threadpool(table_claims.current_name, store, row.location, str(table))
        named[table] = _Named(name=current or recorded, standing=current is not None)

    async with anyio.create_task_group() as group:
        for table in tables:
            group.start_soon(name, table)
    return named


async def _hidden(context: AuthzContext, tables: Sequence[UUID]) -> frozenset[UUID]:
    """The tables of ``tables`` the caller may not see: none with authorization off, else each it holds no
    ``can_get_metadata`` on, judged on its own uuid in one batch."""
    if not tables or (authz := decisions.authorization(context)) is None:
        return frozenset()
    allowed = await authz.batch_check("can_get_metadata", [fga_ids.table_object(str(table)) for table in tables])
    return frozenset(table for table in tables if not allowed.get(fga_ids.table_object(str(table))))


def _link(found: provenance.FoundLink) -> LineageLink:
    commit = None
    if found.version is not None and found.committed_at is not None:
        commit = LinkCommit(
            ref=found.ref,
            version=found.version,
            operation=found.operation,
            author=found.author,
            committed_at=found.committed_at,
            run_id=str(found.run_id) if found.run_id is not None else None,
            job_namespace=found.job_namespace,
            job=found.job,
            input_version=found.input_version,
            input_branch=found.input_branch,
        )
    return LineageLink(output=str(found.out_table), input=str(found.in_table), first_declared_at=found.first_declared_at, commit=commit)


def _in_sight(start: UUID, links: Sequence[provenance.FoundLink], *, hidden: frozenset[UUID], direction: Direction, depth: int) -> dict[UUID, int]:
    """The tables reached from ``start`` in ``direction`` over ``links`` through tables the caller may see alone, within
    ``depth`` links, each at the fewest links of such a path. A table the walk reached only by a path through a hidden
    table, or whose visible path is longer than the depth asked, is not in sight: answered at its visible depth, it would
    tell the reader that a shorter path, and how many hidden tables on it, exists."""
    onward: dict[UUID, list[UUID]] = defaultdict(list)
    for link in links:
        here, there = (link.out_table, link.in_table) if direction is Direction.UPSTREAM else (link.in_table, link.out_table)
        if there not in hidden:
            onward[here].append(there)
    reached, frontier = {start: 0}, [start]
    while frontier and reached[frontier[0]] < depth:
        found = list(dict.fromkeys(there for here in frontier for there in onward[here] if there not in reached))
        reached.update(dict.fromkeys(found, reached[frontier[0]] + 1))
        frontier = found
    return reached


async def _lineage(*, direction: Direction, depth: int, table: ResolvedTableDep, database: DatabaseDep, context: AuthzContext) -> TableLineage:
    start = UUID(table.require_uuid())
    async with database.reading() as session:
        walked = await provenance.walk(session, start, direction="upstream" if direction is Direction.UPSTREAM else "downstream", depth=depth)
    # Judged first, so a table the caller may not see costs no name read.
    hidden = await _hidden(context, [entry.uuid for entry in walked.tables])
    shown = [entry for entry in walked.tables if entry.uuid not in hidden]
    async with database.reading() as session:
        # Every link among the tables walked, the hidden ones' too, to tell a table reached only through one; only the
        # links between tables the caller may see are answered.
        links = await provenance.links_among(session, [start, *(entry.uuid for entry in walked.tables)])
        seen = await provenance.seen(session, [entry.uuid for entry in shown])
    named = await _names_now(context.settings, seen, [entry.uuid for entry in shown])
    in_sight = _in_sight(start, links, hidden=hidden, direction=direction, depth=depth)
    return TableLineage(
        table=fga_ids.canonical_object_id(table.segments),
        uuid=str(start),
        direction=direction,
        depth=depth,
        tables=[
            LineageTable(
                uuid=str(entry.uuid),
                name=named[entry.uuid].name,
                standing=named[entry.uuid].standing,
                depth=in_sight.get(entry.uuid),
                via_hidden=entry.uuid not in in_sight,
            )
            for entry in shown
        ],
        links=[_link(found) for found in links if found.out_table not in hidden and found.in_table not in hidden],
        complete=not walked.beyond and not hidden,
    )


DepthQuery = Annotated[int, Query(ge=1, le=MAX_DEPTH, description="How many links to walk from the table, at most 20.")]


@management_router.get("/{id}/upstream")
async def table_upstream(*, id: str, table: ResolvedTableDep, database: DatabaseDep, context: AuthzContextDep, depth: DepthQuery = MAX_DEPTH) -> TableLineage:
    """What the table was written from: every table a confirmed link leads to from it within ``depth`` links, and the
    links among them with the newest commit that declared each, the tables the caller may not see left out
    (``complete`` false then, and when more lies beyond ``depth`` or past 500 tables). The describer's
    ``can_get_metadata`` on the table."""
    return await _lineage(direction=Direction.UPSTREAM, depth=depth, table=table, database=database, context=context)


@management_router.get("/{id}/downstream")
async def table_downstream(*, id: str, table: ResolvedTableDep, database: DatabaseDep, context: AuthzContextDep, depth: DepthQuery = MAX_DEPTH) -> TableLineage:
    """What was written from the table: every table a confirmed link leads to it from within ``depth`` links, and the
    links among them, as ``upstream`` answers them. The describer's ``can_get_metadata`` on the table."""
    return await _lineage(direction=Direction.DOWNSTREAM, depth=depth, table=table, database=database, context=context)


@management_router.get("/{id}/provenance")
async def version_provenance(
    *,
    id: str,
    table: ResolvedTableDep,
    database: DatabaseDep,
    context: AuthzContextDep,
    version: Annotated[int, Query(ge=0, description="The version whose commit to answer.")],
    branch: Annotated[str | None, Query(description="The ref the version is on. Omit for main.")] = None,
) -> VersionProvenance:
    """The commit behind ``version`` of the table, on ``branch``: its operation, author, time, run and job, and each table
    it declared it read, those the caller may not see left out (``complete`` false then). A branch is answered in the
    incarnation it has now, read off the table's own branch listing: one created again under its name numbers its
    versions again, so a version only an earlier incarnation reached is not answered. The describer's
    ``can_get_metadata`` on the table.

    Raises:
        TableVersionNotFoundError: The catalog recorded no commit of that version.
        TableBranchNotFoundError: The table lists no such branch.
        ServiceUnavailableError: The store did not answer the branch listing.
    """
    table_uuid = UUID(table.require_uuid())
    ref = version_retention.recorded_branch(branch)
    incarnation = ""
    if ref is not None:
        location = table.location or ""
        incarnation = await run_in_threadpool(versions.live_incarnation, location, context.settings.storage_options(plane="data"), table.segments, branch=ref)
    async with database.reading() as session:
        commit = await provenance.commit_at(session, table_uuid, ref=ref, incarnation=incarnation, version=version)
    if commit is None:
        raise TableVersionNotFoundError(f"no commit of version {version}{f' on branch {ref}' if ref else ''} of {id} is recorded")
    read = [UUID(str(entry["uuid"])) for entry in commit.inputs]
    # Judged first, so an input the caller may not see costs no name read.
    hidden = await _hidden(context, read)
    shown = [input_uuid for input_uuid in read if input_uuid not in hidden]
    async with database.reading() as session:
        seen = await provenance.seen(session, shown)
    named = await _names_now(context.settings, seen, shown)
    inputs = [
        ProvenanceInput(
            uuid=str(input_uuid),
            name=named[input_uuid].name,
            standing=named[input_uuid].standing,
            version=int(entry["version"]),
            branch=entry.get("branch"),
        )
        for input_uuid, entry in zip(read, commit.inputs, strict=True)
        if input_uuid not in hidden
    ]
    return VersionProvenance(
        table=fga_ids.canonical_object_id(table.segments),
        uuid=str(table_uuid),
        version=commit.version,
        branch=commit.ref or None,
        operation=commit.operation,
        author=commit.author,
        committed_at=commit.committed_at,
        run_id=str(commit.run_id) if commit.run_id is not None else None,
        job_namespace=commit.job_namespace,
        job=commit.job,
        inputs=inputs,
        complete=not hidden,
    )
