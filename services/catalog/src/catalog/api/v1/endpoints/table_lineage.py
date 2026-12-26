"""The endpoints that answer a table's lineage and a project's commits from the catalog's own provenance (ADR 0231).

The router asks `can_get_metadata` on the table named in the path. Every other table is judged here, and an answer must
tell the caller nothing about one it may not see: neither its name or uuid, nor how many such tables lie on a path.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import TableVersionNotFoundError
from pydantic import BaseModel

from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import DatabaseDep, ResolvedTableDep
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.api.v1.endpoints.projects import ReadableProject, readable_project
from catalog.core import version_retention
from catalog.core.storable import MAX_INTEGER
from catalog.services import provenance, table_claims
from catalog.services.grant_reconcile import minted_uuid
from catalog.services.provenance import CommitKey, ProjectCommit
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.governed import fga_ids


management_router = APIRouter(prefix="/management/v1/table", tags=["lineage"])
projects_router = APIRouter(prefix="/management/v1/projects", tags=["lineage"])

#: How far a walk goes when the caller names no depth, and the furthest it goes.
MAX_DEPTH = 20


class Direction(StrEnum):
    """Which way a lineage answer walks from its table."""

    UPSTREAM = "upstream"
    DOWNSTREAM = "downstream"


class LineageTable(BaseModel):
    """A table the lineage reached.

    `name` is its name now, or the last one recorded when `standing` is false because the table no longer exists. `depth` is
    the fewest links to it. When it is reached only through tables the caller may not see, `via_hidden` is true and `depth`
    is `null`.
    """

    uuid: str
    name: str
    standing: bool
    depth: int | None
    via_hidden: bool = False


class LinkCommit(BaseModel):
    """The newest commit that declared a link, with the version and branch of the input it read."""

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
    """That the table `output` was written from the table `input`, both uuids.

    `commit` is null for the link of a registered clone, which no commit declares.
    """

    output: str
    input: str
    first_declared_at: datetime
    commit: LinkCommit | None = None


class TableLineage(BaseModel):
    """What a table was written from, or what was written from it, within `depth` links.

    `complete` is false when a table was left out because the caller may not see it, or when more tables lie beyond.
    """

    table: str
    uuid: str
    direction: Direction
    depth: int
    tables: list[LineageTable]
    links: list[LineageLink]
    complete: bool


class ProvenanceInput(BaseModel):
    """A table a commit declared it read, at the version and on the branch it read."""

    uuid: str
    name: str
    standing: bool
    version: int
    branch: str | None = None


class VersionProvenance(BaseModel):
    """The commit behind one version of a table: what it did, who made it, under which run, and what it read.

    `complete` is false when an input was left out because the caller may not see it.
    """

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
    complete: bool


class CommitOfProject(BaseModel):
    """One commit of a project's table: the version it wrote, what it did, who made it and under which run.

    `table` is the table's name now, or the last one recorded when `standing` is false because the table was dropped.
    `branch` is null for main.
    """

    table: str
    uuid: str
    standing: bool
    version: int
    branch: str | None = None
    operation: str
    author: str | None = None
    run_id: str | None = None
    job_namespace: str | None = None
    job: str | None = None
    committed_at: datetime


class ProjectCommits(BaseModel):
    """A page of a project's commits, newest first.

    `complete` is false when a commit among these was left out because the caller may not see its table. A table whose drop
    was released, or that was deregistered or removed with its warehouse, is not listed and does not make a page incomplete.
    """

    project: str
    commits: list[CommitOfProject]
    complete: bool
    page_token: str | None = None


class _Named(BaseModel):
    name: str
    standing: bool


def _names_now(database: Database, seen: dict[UUID, provenance.SeenTable], tables: Sequence[UUID]) -> dict[UUID, _Named]:
    """Each table's name now, or the last one recorded for a table that no longer exists. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    located = [table for table in tables if (row := seen.get(table)) is not None and row.location]
    records = [table_claims.TableRecord(location=seen[table].location or "", uuid=str(table)) for table in located]
    current = dict(zip(located, table_claims.names_now(database, records), strict=True))
    named: dict[UUID, _Named] = {}
    for table in tables:
        row = seen.get(table)
        now = current.get(table)
        named[table] = _Named(name=now or (row.name if row is not None else str(table)), standing=now is not None)
    return named


async def _hidden(context: AuthzContext, tables: Sequence[UUID]) -> frozenset[UUID]:
    """The tables the caller may not see, none with authorization off."""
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
    """The fewest links to each table reached from `start` through visible tables only, within `depth` links.

    A table whose visible path is longer than `depth` is left out: its depth would reveal a shorter path through hidden
    tables.
    """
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
    hidden = await _hidden(context, [entry.uuid for entry in walked.tables])
    shown = [entry for entry in walked.tables if entry.uuid not in hidden]
    async with database.reading() as session:
        # The hidden tables' links are read too, to find what is reached only through them.
        links = await provenance.links_among(session, [start, *(entry.uuid for entry in walked.tables)])
        seen = await provenance.seen(session, [entry.uuid for entry in shown])
    named = await run_in_threadpool(_names_now, database, seen, [entry.uuid for entry in shown])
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
async def get_table_upstream(
    *,
    id: str,  # noqa: ARG001
    table: ResolvedTableDep,
    database: DatabaseDep,
    context: AuthzContextDep,
    depth: DepthQuery = MAX_DEPTH,
) -> TableLineage:
    """List the tables a table was written from, and the links between them.

    Requires `can_get_metadata` on the table. The answer goes back at most `depth` links and holds at most 500 tables, and
    each link carries the newest commit that declared it. Tables the caller may not see are left out with their links.
    `complete` is false when any was left out or more lie beyond.
    """
    return await _lineage(direction=Direction.UPSTREAM, depth=depth, table=table, database=database, context=context)


@management_router.get("/{id}/downstream")
async def get_table_downstream(
    *,
    id: str,  # noqa: ARG001
    table: ResolvedTableDep,
    database: DatabaseDep,
    context: AuthzContextDep,
    depth: DepthQuery = MAX_DEPTH,
) -> TableLineage:
    """List the tables that were written from a table, and the links between them.

    Requires `can_get_metadata` on the table. The answer goes forward at most `depth` links and holds at most 500 tables,
    and each link carries the newest commit that declared it. Tables the caller may not see are left out with their links.
    `complete` is false when any was left out or more lie beyond.
    """
    return await _lineage(direction=Direction.DOWNSTREAM, depth=depth, table=table, database=database, context=context)


@management_router.get("/{id}/provenance")
async def get_version_provenance(
    *,
    id: str,
    table: ResolvedTableDep,
    database: DatabaseDep,
    context: AuthzContextDep,
    version: Annotated[
        int | None, Query(ge=0, le=MAX_INTEGER, description="The version whose commit to answer. Omit for the last commit that changed rows or columns.")
    ] = None,
    branch: Annotated[str | None, Query(description="The branch the version is on. Omit for main.")] = None,
) -> VersionProvenance:
    """Describe the commit that made one version of a table, and the tables it read.

    Without `version`, the answer is the table's last write: the newest recorded commit that changed its rows or columns,
    passing over index changes, compactions and metadata changes.

    Requires `can_get_metadata` on the table. Tables the caller may not see are left out, and `complete` is then false. A
    branch that was deleted and created again under its name answers only for the versions it has had since.

    Refused with 404 when the table has no such branch or no such commit is recorded, and with 503 when the table's
    branches cannot be read.
    """
    table_uuid = UUID(table.require_uuid())
    ref = version_retention.recorded_branch(branch)
    incarnation = ""
    if ref is not None:
        location = table.location or ""
        incarnation = await run_in_threadpool(versions.live_incarnation, location, context.settings.storage_options(plane="data"), table.segments, branch=ref)
    async with database.reading() as session:
        if version is None:
            commit = await provenance.last_write(session, table_uuid, ref=ref, incarnation=incarnation)
        else:
            commit = await provenance.commit_at(session, table_uuid, ref=ref, incarnation=incarnation, version=version)
    if commit is None:
        if version is None:
            raise TableVersionNotFoundError(f"no write of {f'branch {ref} of ' if ref else ''}{id} is recorded")
        raise TableVersionNotFoundError(f"no commit of version {version}{f' on branch {ref}' if ref else ''} of {id} is recorded")
    read = [UUID(str(entry["uuid"])) for entry in commit.inputs]
    hidden = await _hidden(context, read)
    shown = [input_uuid for input_uuid in read if input_uuid not in hidden]
    async with database.reading() as session:
        seen = await provenance.seen(session, shown)
    named = await run_in_threadpool(_names_now, database, seen, shown)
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


@projects_router.get("/{project_id}/commits")
async def list_project_commits(
    *,
    readable: Annotated[ReadableProject, Depends(readable_project)],
    context: AuthzContextDep,
    database: DatabaseDep,
    tokens: ListingTokensDep,
    limit: ListLimit,
    page_token: str | None = None,
) -> ProjectCommits:
    """List the commits the catalog recorded on a project's tables, newest first, a page at a time.

    Answered to the callers who may read the project; anyone else gets 404, as for a project that does not exist. A
    commit is listed to a caller with `can_get_metadata` on its table, those of a dropped table included until its drop is
    released, which revokes every grant on it. `complete` is false when one on this page was left out, and always for a
    caller who reads only part of the project. A table whose drop was released, or that was deregistered or removed with its
    warehouse, is not listed and does not make a page incomplete.

    A page may be short, or empty, while more commits follow: read on while the answer has a `page_token`.
    """
    authz = decisions.authorization(context)
    held = await visible_pages.seen_by(authz, "table")
    among = None if held is None else {UUID(found) for obj in held if (found := minted_uuid(obj)) is not None}
    project = readable.record
    listing = f"commits of {project.id}"
    after = tokens.read(listing, page_token, CommitKey)
    judged: list[ProjectCommit] = []

    async def fetch(cursor: CommitKey | None, size: int) -> list[tuple[CommitKey, ProjectCommit]]:
        async with database.reading() as session:
            found = await provenance.project_commits(session, project.id, after=cursor, limit=size, among=among)
        return [(commit.key, commit) for commit in found]

    async def judged_on(commits: Sequence[ProjectCommit]) -> list[str | None]:
        judged.extend(commits)
        return [fga_ids.table_object(str(commit.table.uuid)) for commit in commits]

    page, last = await visible_pages.judged_rows(authz, relation=visible_pages.LISTING_RELATION, fetch=fetch, objects_of=judged_on, after=after, limit=limit)
    # A complete page would tell someone who is no member when another table of the project is written.
    left_out = not readable.whole or len(page) < sum(last is None or not last.newer_than(commit.key) for commit in judged)
    if among is not None and not left_out:
        async with database.reading() as session:
            unread = await provenance.project_commits(session, project.id, after=after, limit=1, outside=among)
        left_out = any(last is None or commit.key.newer_than(last) for commit in unread)
    seen = {commit.table.uuid: commit.table for commit in page}
    named = await run_in_threadpool(_names_now, database, seen, list(seen))
    return ProjectCommits(
        project=project.id,
        commits=[
            CommitOfProject(
                table=named[commit.table.uuid].name,
                uuid=str(commit.table.uuid),
                standing=named[commit.table.uuid].standing,
                version=commit.key.version,
                branch=commit.key.ref or None,
                operation=commit.operation,
                author=commit.who.author,
                run_id=str(commit.who.run_id) if commit.who.run_id is not None else None,
                job_namespace=commit.who.job_namespace,
                job=commit.who.job,
                committed_at=commit.committed_at,
            )
            for commit in page
        ],
        complete=not left_out,
        page_token=tokens.seal(listing, last),
    )
