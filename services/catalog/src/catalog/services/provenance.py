"""Which tables were written from which, as rows of the catalog's database (ADR 0231).

`provenance` holds a row for each commit the catalog announced, `provenance_links` a row for each pair of tables a commit or
a clone's registration confirmed, and `provenance_tables` where each table was last seen. `provenance_declared` holds the
pairs a door declared before its commit, so an erasure also finds a commit that landed while the catalog died before
announcing it.

Never delete a declaration. A failed commit cannot always be told from one that landed with its answer lost, and an erasure
that misses a landed commit is released too early. Commits upsert their links in order of the input's uuid, so that two
commits do not deadlock.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from functools import partial
from typing import Any, Final, Literal
from uuid import UUID

import anyio.from_thread
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Uuid, any_, func, literal, or_, text
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.lineage_emit import NOT_WRITES
from catalog.core.provenance_commits import Commit
from catalog.core.rows import ProvenanceRow, ProvenanceTableRow
from catalog.services import commit_rows
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path


__all__ = [
    "MAX_TABLES",
    "CommitKey",
    "CommitWho",
    "Declaration",
    "Direction",
    "FoundLink",
    "ProjectCommit",
    "RecordedCommit",
    "SeenTable",
    "Walk",
    "WalkedTable",
    "authors_among",
    "commit_at",
    "commits_among",
    "declare",
    "derived_to_the_last",
    "first_declared",
    "last_write",
    "link_clone",
    "link_clone_from_thread",
    "links_among",
    "project_commits",
    "record",
    "recorded_since",
    "seen",
    "tables_by_author",
    "walk",
]

#: The most tables one walk answers. A walk that reaches more sets `Walk.beyond`.
MAX_TABLES: Final = 500

#: `upstream` leads to what a table was written from, `downstream` to what was written from it.
type Direction = Literal["upstream", "downstream"]


class SeenTable(BaseModel):
    """A table as provenance names it, with its location where that is known."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    name: str
    location: str | None = None


async def _execute(session: AsyncSession, statement: Any, params: dict[str, Any]) -> Any:  # noqa: ANN401 — a textual statement and its result
    return await (await session.connection()).execute(statement, params)


async def _see(session: AsyncSession, tables: Sequence[SeenTable]) -> None:
    """Record each table's name, and its location where one is given."""
    latest = {table.uuid: table for table in tables}
    if not latest:
        return
    rows = [
        {"table_uuid": table.uuid, "name": table.name, "location": decoded_path(table.location) if table.location else None}
        for table in sorted(latest.values(), key=lambda table: table.uuid)
    ]
    statement = insert(ProvenanceTableRow).values(rows)
    excluded = statement.excluded
    location = func.coalesce(excluded.location, col(ProvenanceTableRow.location))
    await session.exec(
        statement.on_conflict_do_update(
            index_elements=["table_uuid"],
            set_={"name": excluded.name, "location": location, "seen_at": func.now()},
            where=or_(col(ProvenanceTableRow.name) != excluded.name, col(ProvenanceTableRow.location).is_distinct_from(location)),
        )
    )


_DECLARE: Final = text(
    "INSERT INTO rask.provenance_declared (out_table, in_table) "
    "SELECT :out_table, given.in_table FROM unnest(CAST(:inputs AS uuid[])) AS given(in_table) "
    "WHERE NOT EXISTS (SELECT 1 FROM rask.provenance_links l WHERE l.out_table = :out_table AND l.in_table = given.in_table) "
    "ON CONFLICT DO NOTHING"
)


async def declare(session: AsyncSession, *, output: SeenTable, inputs: Sequence[SeenTable]) -> None:
    """Record, before a commit of `output`, that it reads `inputs`. Repeating it writes nothing new."""
    await _see(session, [output, *inputs])
    if not inputs:
        return
    await _execute(session, _DECLARE, {"out_table": output.uuid, "inputs": sorted({table.uuid for table in inputs})})


_LINK: Final = text(
    "INSERT INTO rask.provenance_links AS l "
    "(out_table, in_table, first_declared_at, last_ref, last_incarnation, last_version, last_committed_at) "
    "SELECT :out_table, :in_table, COALESCE((SELECT min(d.declared_at) FROM rask.provenance_declared d "
    "WHERE d.out_table = :out_table AND d.in_table = :in_table), :committed_at), :ref, :incarnation, :version, :committed_at "
    "ON CONFLICT (out_table, in_table) DO UPDATE SET last_ref = EXCLUDED.last_ref, last_incarnation = EXCLUDED.last_incarnation, "
    "last_version = EXCLUDED.last_version, last_committed_at = EXCLUDED.last_committed_at "
    "WHERE l.last_committed_at IS NULL OR l.last_committed_at < EXCLUDED.last_committed_at"
)

_CLONE_LINK: Final = text(
    "INSERT INTO rask.provenance_links (out_table, in_table, first_declared_at) "
    "SELECT :out_table, source, now() FROM unnest(CAST(:sources AS uuid[])) AS source ON CONFLICT DO NOTHING"
)


async def record(session: AsyncSession, commit: Commit) -> None:
    """Record `commit` and the links it confirms.

    Call it in the transaction that records the commit's event, so a commit has both or neither. It may be repeated.
    """
    ref, incarnation = commit.ref or "", (commit.incarnation or "") if commit.ref else ""
    inputs = sorted({entry.uuid: entry for entry in commit.inputs}.values(), key=lambda entry: entry.uuid)
    stored = [{"uuid": str(entry.uuid), "version": entry.version, **({"branch": entry.branch} if entry.branch else {})} for entry in inputs]
    await session.exec(
        insert(ProvenanceRow)
        .values(
            table_uuid=commit.table_uuid,
            ref=ref,
            incarnation=incarnation,
            version=commit.version,
            operation=commit.operation,
            author=commit.author,
            run_id=commit.run_id,
            job_namespace=commit.job_namespace,
            job=commit.job,
            committed_at=commit.committed_at,
            event_id=commit.event_id,
            inputs=stored,
        )
        .on_conflict_do_nothing()
    )
    for entry in inputs:
        await _execute(
            session,
            _LINK,
            {
                "out_table": commit.table_uuid,
                "in_table": entry.uuid,
                "committed_at": commit.committed_at,
                "ref": ref,
                "incarnation": incarnation,
                "version": commit.version,
            },
        )
    await _see(
        session,
        [SeenTable(uuid=commit.table_uuid, name=commit.name, location=commit.location), *(SeenTable(uuid=entry.uuid, name=entry.name) for entry in inputs)],
    )


async def link_clone(session: AsyncSession, *, clone: SeenTable, sources: Sequence[SeenTable]) -> None:
    """Record that the registered shallow clone `clone` reads through `sources`. These links name no commit."""
    if not sources:
        return
    await _execute(session, _CLONE_LINK, {"out_table": clone.uuid, "sources": sorted({source.uuid for source in sources})})
    await _see(session, [clone, *sources])


def link_clone_from_thread(database: Database, *, clone: SeenTable, sources: Sequence[SeenTable]) -> None:
    """`link_clone` from a worker thread, in a transaction of its own on the request's event loop.

    Raises:
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused a statement.
    """

    async def linked() -> None:
        async with database.writing() as session:
            await link_clone(session, clone=clone, sources=sources)

    anyio.from_thread.run(linked)


class Declaration:
    """The inputs a door declares for the commit it is about to make."""

    def __init__(self, database: Database, *, inputs: Sequence[SeenTable]) -> None:
        self._database = database
        self._inputs = list(inputs)

    @property
    def inputs(self) -> list[SeenTable]:
        """The tables the commit reads."""
        return list(self._inputs)

    async def declare(self, output: SeenTable) -> None:
        """Declare the inputs for a commit of `output`, in a transaction of its own.

        Call it before each attempt of the commit, and make no commit if it raises.

        Raises:
            ServiceUnavailableError: The database did not answer.
            InternalError: The database refused a statement.
        """
        if not self._inputs:
            return
        async with self._database.filing() as session:
            await declare(session, output=output, inputs=self._inputs)

    def declare_from_thread(self, output: SeenTable) -> None:
        """`declare` from a worker thread, on the request's event loop."""
        anyio.from_thread.run(partial(self.declare, output))


class WalkedTable(BaseModel):
    """A table a walk reached. `depth` is the fewest links from the start."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    depth: int


class Walk(BaseModel):
    """The tables a walk reached, at most `MAX_TABLES`, and whether more lie beyond them."""

    model_config = ConfigDict(frozen=True)

    tables: list[WalkedTable]
    beyond: bool


_UPSTREAM_STEP: Final = text(
    "SELECT DISTINCT in_table AS tbl FROM rask.provenance_links WHERE out_table = ANY(CAST(:frontier AS uuid[])) "
    "AND NOT in_table = ANY(CAST(:met AS uuid[])) ORDER BY tbl LIMIT :limit"
)
_DOWNSTREAM_STEP: Final = text(
    "SELECT DISTINCT out_table AS tbl FROM rask.provenance_links WHERE in_table = ANY(CAST(:frontier AS uuid[])) "
    "AND NOT out_table = ANY(CAST(:met AS uuid[])) ORDER BY tbl LIMIT :limit"
)


async def _step(session: AsyncSession, direction: Direction, *, frontier: Sequence[UUID], met: set[UUID], limit: int) -> list[UUID]:
    statement = _UPSTREAM_STEP if direction == "upstream" else _DOWNSTREAM_STEP
    rows = await _execute(session, statement, {"frontier": list(frontier), "met": list(met), "limit": limit})
    return [row.tbl for row in rows]


#: One step of an erasure's walk. It counts a declared pair whose commit is not confirmed, since the table may already hold the
#: data to erase.
_DERIVED_STEP: Final = text(
    "SELECT out_table AS tbl FROM rask.provenance_links WHERE in_table = ANY(CAST(:frontier AS uuid[])) "
    "UNION SELECT out_table FROM rask.provenance_declared WHERE in_table = ANY(CAST(:frontier AS uuid[]))"
)


async def derived_to_the_last(session: AsyncSession, start: UUID) -> list[WalkedTable]:
    """Every table written from `start`, directly or through others, nearest first and without `start` itself.

    It has no limit, and it follows declared pairs too, so it can name a table whose commit failed. An erasure must miss none.
    """
    met, frontier, tables = {start}, [start], list[WalkedTable]()
    depth = 0
    while frontier:
        depth += 1
        rows = await _execute(session, _DERIVED_STEP, {"frontier": frontier})
        frontier = sorted({row.tbl for row in rows} - met)
        tables += [WalkedTable(uuid=table, depth=depth) for table in frontier]
        met.update(frontier)
    return tables


_FIRST_DECLARED: Final = text(
    "SELECT declared.out_table, min(declared.at) AS at FROM ("
    "SELECT out_table, first_declared_at AS at FROM rask.provenance_links "
    "WHERE out_table = ANY(CAST(:tables AS uuid[])) AND in_table = ANY(CAST(:inputs AS uuid[])) "
    "UNION ALL SELECT out_table, declared_at FROM rask.provenance_declared "
    "WHERE out_table = ANY(CAST(:tables AS uuid[])) AND in_table = ANY(CAST(:inputs AS uuid[]))"
    ") AS declared GROUP BY declared.out_table"
)


async def first_declared(session: AsyncSession, tables: Sequence[UUID], *, inputs: Sequence[UUID]) -> dict[UUID, datetime]:
    """When each of `tables` was first declared or confirmed as written from one of `inputs`. The others are left out."""
    if not tables or not inputs:
        return {}
    rows = await _execute(session, _FIRST_DECLARED, {"tables": sorted(set(tables)), "inputs": sorted(set(inputs))})
    return {row.out_table: row.at for row in rows}


async def walk(session: AsyncSession, start: UUID, *, direction: Direction, depth: int) -> Walk:
    """The tables within `depth` links of `start`, nearest first and without `start` itself. It reads confirmed links only."""
    met, frontier, tables = {start}, [start], list[WalkedTable]()
    level = 0
    while frontier and level < depth:
        room = MAX_TABLES - len(tables)
        found = await _step(session, direction, frontier=frontier, met=met, limit=room + 1)
        if len(found) > room:
            tables += [WalkedTable(uuid=table, depth=level + 1) for table in found[:room]]
            return Walk(tables=tables, beyond=True)
        level += 1
        tables += [WalkedTable(uuid=table, depth=level) for table in found]
        met.update(found)
        frontier = found
    beyond = bool(frontier) and bool(await _step(session, direction, frontier=frontier, met=met, limit=1))
    return Walk(tables=tables, beyond=beyond)


class FoundLink(BaseModel):
    """A link between two tables, and the newest commit that confirmed it. A clone's link names no commit."""

    model_config = ConfigDict(frozen=True)

    out_table: UUID
    in_table: UUID
    first_declared_at: datetime
    ref: str | None = None
    version: int | None = None
    committed_at: datetime | None = None
    operation: str | None = None
    author: str | None = None
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None
    input_version: int | None = None
    input_branch: str | None = None


_LINKS_AMONG: Final = text(
    "SELECT l.out_table, l.in_table, l.first_declared_at, l.last_ref, l.last_version, l.last_committed_at, "
    "p.operation, p.author, p.run_id, p.job_namespace, p.job, p.inputs "
    "FROM rask.provenance_links l LEFT JOIN rask.provenance p ON p.table_uuid = l.out_table AND p.ref = l.last_ref "
    "AND p.incarnation = l.last_incarnation AND p.version = l.last_version "
    "WHERE l.out_table = ANY(CAST(:tables AS uuid[])) AND l.in_table = ANY(CAST(:tables AS uuid[])) ORDER BY l.out_table, l.in_table"
)


def _input_of(inputs: list[dict[str, Any]] | None, in_table: UUID) -> dict[str, Any]:
    return next((entry for entry in inputs or [] if entry.get("uuid") == str(in_table)), {})


async def links_among(session: AsyncSession, tables: Sequence[UUID]) -> list[FoundLink]:
    """Every link between two of `tables`."""
    if not tables:
        return []
    rows = await _execute(session, _LINKS_AMONG, {"tables": sorted(set(tables))})
    found = []
    for row in rows:
        named = _input_of(row.inputs, row.in_table)
        found.append(
            FoundLink(
                out_table=row.out_table,
                in_table=row.in_table,
                first_declared_at=row.first_declared_at,
                ref=row.last_ref or None,
                version=row.last_version,
                committed_at=row.last_committed_at,
                operation=row.operation,
                author=row.author,
                run_id=row.run_id,
                job_namespace=row.job_namespace,
                job=row.job,
                input_version=named.get("version"),
                input_branch=named.get("branch"),
            )
        )
    return found


async def seen(session: AsyncSession, tables: Sequence[UUID]) -> dict[UUID, SeenTable]:
    """Where each of `tables` was last seen. A table provenance does not name is left out."""
    if not tables:
        return {}
    # One array parameter: an erasure's walk names any number of tables.
    rows = await session.exec(select(ProvenanceTableRow).where(col(ProvenanceTableRow.table_uuid) == any_(literal(sorted(set(tables)), ARRAY(Uuid)))))
    return {row.table_uuid: SeenTable(uuid=row.table_uuid, name=row.name, location=row.location) for row in rows}


async def commit_at(session: AsyncSession, table: UUID, *, ref: str | None, incarnation: str, version: int) -> ProvenanceRow | None:
    """The recorded commit of `version`, or `None`.

    Args:
        session: The session to read in.
        table: The table's uuid.
        ref: The branch, or `None` for main.
        incarnation: Which branch of that name is meant, since one made again numbers its versions again. Ignored for main.
        version: The version on that ref.
    """
    rows = await session.exec(
        select(ProvenanceRow).where(
            col(ProvenanceRow.table_uuid) == table,
            col(ProvenanceRow.ref) == (ref or ""),
            col(ProvenanceRow.incarnation) == (incarnation if ref else ""),
            col(ProvenanceRow.version) == version,
        )
    )
    return rows.first()


async def last_write(session: AsyncSession, table: UUID, *, ref: str | None, incarnation: str) -> ProvenanceRow | None:
    """The newest recorded commit on a ref that changed the table's rows or columns, or `None`.

    Args:
        session: The session to read in.
        table: The table's uuid.
        ref: The branch, or `None` for main.
        incarnation: Which branch of that name is meant, as for `commit_at`.
    """
    rows = await session.exec(
        select(ProvenanceRow)
        .where(
            col(ProvenanceRow.table_uuid) == table,
            col(ProvenanceRow.ref) == (ref or ""),
            col(ProvenanceRow.incarnation) == (incarnation if ref else ""),
            col(ProvenanceRow.operation).not_in(sorted(NOT_WRITES)),
        )
        .order_by(col(ProvenanceRow.version).desc())
        .limit(1)
    )
    return rows.first()


#: Answered from the index on `(table_uuid, recorded_at)` alone, which carries these three columns.
_RECORDED_SINCE: Final = text("SELECT ref, incarnation, version FROM rask.provenance WHERE table_uuid = :table AND recorded_at >= :since")

#: The `LIMIT` in the lateral subquery holds Postgres to one primary key lookup for each version asked. With
#: `version = ANY(:versions)` the generic plan of a prepared statement reads the table's whole history (Postgres 19.0).
_RECORDED_AMONG: Final = text(
    "SELECT asked.version FROM unnest(CAST(:versions AS bigint[])) AS asked(version) CROSS JOIN LATERAL"
    " (SELECT 1 FROM rask.provenance AS p WHERE p.table_uuid = :table AND p.ref = :ref AND p.incarnation = :incarnation"
    " AND p.version = asked.version LIMIT 1) AS hit"
)


class CommitWho(BaseModel):
    """The author of a recorded commit and the run that made it, where they were recorded."""

    model_config = ConfigDict(frozen=True)

    author: str | None = None
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None


class RecordedCommit(CommitWho):
    """Who made a recorded commit, and the catalog's own name for its operation."""

    recorded_operation: str


#: The lateral `LIMIT` is there for the reason given at `_RECORDED_AMONG`.
_COMMITS_AMONG: Final = text(
    "SELECT asked.version, hit.operation, hit.author, hit.run_id, hit.job_namespace, hit.job"
    " FROM unnest(CAST(:versions AS bigint[])) AS asked(version)"
    " CROSS JOIN LATERAL (SELECT p.operation, p.author, p.run_id, p.job_namespace, p.job FROM rask.provenance AS p WHERE p.table_uuid = :table"
    " AND p.ref = :ref AND p.incarnation = :incarnation AND p.version = asked.version LIMIT 1) AS hit"
)


async def commits_among(session: AsyncSession, table: UUID, *, versions: Sequence[int]) -> dict[int, RecordedCommit]:
    """Who made each of `versions` on `table`'s main, and by which operation. A version the catalog did not record is left out."""
    if not versions:
        return {}
    rows = await _execute(session, _COMMITS_AMONG, {"table": table, "ref": "", "incarnation": "", "versions": list(versions)})
    return {
        int(row.version): RecordedCommit(recorded_operation=row.operation, author=row.author, run_id=row.run_id, job_namespace=row.job_namespace, job=row.job)
        for row in rows
    }


class CommitKey(BaseModel):
    """Where a commit sorts in a project's listing: by when the catalog recorded it, then by its own key."""

    model_config = ConfigDict(frozen=True)

    recorded_at: datetime
    table_uuid: UUID
    ref: str
    incarnation: str
    version: int

    def newer_than(self, other: CommitKey) -> bool:
        """Whether this commit is listed before `other`, as the database orders them."""
        mine, others = ((key.recorded_at, key.table_uuid, key.ref, key.incarnation, key.version) for key in (self, other))
        return mine > others


class ProjectCommit(BaseModel):
    """A recorded commit of a project's table, with the table as it was last seen."""

    model_config = ConfigDict(frozen=True)

    key: CommitKey
    table: SeenTable
    operation: str
    committed_at: datetime
    who: CommitWho


_NEWEST_FIRST: Final = "p.recorded_at DESC, p.table_uuid DESC, p.ref DESC, p.incarnation DESC, p.version DESC"

_AFTER_A_KEY: Final = (
    " AND (p.recorded_at, p.table_uuid, p.ref, p.incarnation, p.version)"
    " < (CAST(:recorded_at AS timestamptz), CAST(:table_uuid AS uuid), CAST(:ref AS text), CAST(:incarnation AS text), CAST(:version AS bigint))"
)


def _commits_of_a_project(after_a_key: str) -> str:
    """The statement of `project_commits`, its rows bounded by `after_a_key`.

    A table belongs to the project of the warehouse its name starts with, and no rename moves it to another warehouse. Its
    provenance outlives its row in `rask.governed_objects`, and once that row is gone the name says nothing: another project
    may hold a warehouse of the same id. A released drop holds no grant, so nobody could see its
    commits, yet its row stays until its bytes are purged: it is left out here. The tables with the newest commits are found
    first, so a project of many tables costs one index probe a table and reads whole commits of at most `:limit` tables.
    """
    return (
        "WITH of_project AS (SELECT t.table_uuid, t.name, t.location FROM rask.provenance_tables t"  # noqa: S608 — `after_a_key` is a constant of this module
        " JOIN rask.warehouses w ON w.id = split_part(t.name, '$', 1) COLLATE \"C\""
        " JOIN rask.governed_objects o ON o.object_uuid = t.table_uuid AND o.released_at IS NULL WHERE w.project = :project"
        " AND (CAST(:among AS uuid[]) IS NULL OR t.table_uuid = ANY(CAST(:among AS uuid[])))"
        " AND (CAST(:outside AS uuid[]) IS NULL OR t.table_uuid <> ALL(CAST(:outside AS uuid[])))),"
        " newest AS (SELECT t.* FROM of_project t CROSS JOIN LATERAL (SELECT p.recorded_at FROM rask.provenance p"
        f" WHERE p.table_uuid = t.table_uuid{after_a_key} ORDER BY p.recorded_at DESC LIMIT 1) h"
        " ORDER BY h.recorded_at DESC, t.table_uuid DESC LIMIT :limit)"
        " SELECT t.name, t.location, p.* FROM newest t CROSS JOIN LATERAL (SELECT p.recorded_at, p.table_uuid, p.ref, p.incarnation, p.version,"
        " p.operation, p.author, p.run_id, p.job_namespace, p.job, p.committed_at FROM rask.provenance p"
        f" WHERE p.table_uuid = t.table_uuid{after_a_key} ORDER BY {_NEWEST_FIRST} LIMIT :limit) p"
        f" ORDER BY {_NEWEST_FIRST} LIMIT :limit"
    )


_FIRST_COMMITS: Final = text(_commits_of_a_project(""))
_NEXT_COMMITS: Final = text(_commits_of_a_project(_AFTER_A_KEY))


async def project_commits(
    session: AsyncSession,
    project: str,
    *,
    after: CommitKey | None,
    limit: int,
    among: Collection[UUID] | None = None,
    outside: Collection[UUID] | None = None,
) -> list[ProjectCommit]:
    """Up to `limit` recorded commits after `after`, newest first, of the project's tables that stand or whose drop is not released.

    Args:
        session: The session to read in.
        project: The project's id.
        after: The key to resume after.
        limit: The most commits to answer.
        among: The only tables to read; `None` reads every table.
        outside: The tables to leave out; `None` leaves out none.
    """
    params = {
        "project": project,
        "limit": limit,
        "among": None if among is None else sorted(among),
        "outside": None if outside is None else sorted(outside),
        **({} if after is None else after.model_dump()),
    }
    rows = await _execute(session, _FIRST_COMMITS if after is None else _NEXT_COMMITS, params)
    return [
        ProjectCommit(
            key=CommitKey(recorded_at=row.recorded_at, table_uuid=row.table_uuid, ref=row.ref, incarnation=row.incarnation, version=row.version),
            table=SeenTable(uuid=row.table_uuid, name=row.name, location=row.location),
            operation=row.operation,
            committed_at=row.committed_at,
            who=CommitWho(author=row.author, run_id=row.run_id, job_namespace=row.job_namespace, job=row.job),
        )
        for row in rows
    ]


async def recorded_since(session: AsyncSession, table: UUID, *, since: datetime) -> frozenset[tuple[str, int]]:
    """The commits of `table` recorded at or after `since`, each as its `commit_rows.ref_key` and version.

    `since` is compared with the database's time of recording. A commit's own time comes from its writer's clock, which may be
    wrong.
    """
    rows = await _execute(session, _RECORDED_SINCE, {"table": table, "since": since})
    return frozenset((commit_rows.ref_key(row.ref or None, row.incarnation or None), int(row.version)) for row in rows)


async def recorded_among(session: AsyncSession, table: UUID, *, branch: str | None, branch_identifier: str | None, versions: Sequence[int]) -> frozenset[int]:
    """Which of `versions` the catalog recorded on `branch`, or on main for `None`."""
    if not versions:
        return frozenset()
    params = {"table": table, "ref": branch or "", "incarnation": branch_identifier or "", "versions": list(versions)}
    rows = await _execute(session, _RECORDED_AMONG, params)
    return frozenset(int(row.version) for row in rows)


_AUTHORS_AMONG: Final = text(
    "SELECT asked.author FROM unnest(CAST(:authors AS text[])) AS asked(author)"
    " WHERE EXISTS (SELECT 1 FROM rask.provenance p WHERE p.author = asked.author AND p.table_uuid = ANY(CAST(:tables AS uuid[])))"
)

_TABLES_BY_AUTHOR: Final = text(
    "SELECT asked.author, hit.table_uuid FROM unnest(CAST(:authors AS text[])) AS asked(author) CROSS JOIN LATERAL"
    " (SELECT DISTINCT p.table_uuid FROM rask.provenance p WHERE p.author = asked.author"
    " AND EXISTS (SELECT 1 FROM rask.governed_objects o WHERE o.object_uuid = p.table_uuid) ORDER BY p.table_uuid LIMIT :most) AS hit"
)


async def authors_among(session: AsyncSession, authors: Collection[str], *, tables: Collection[UUID]) -> frozenset[str]:
    """Those of `authors` who made a recorded commit to one of `tables`, on any branch."""
    if not authors or not tables:
        return frozenset()
    rows = await _execute(session, _AUTHORS_AMONG, {"authors": sorted(authors), "tables": sorted(tables)})
    return frozenset(row.author for row in rows)


async def tables_by_author(session: AsyncSession, authors: Collection[str], *, most: int) -> dict[str, list[UUID]]:
    """Up to `most` of the tables each of `authors` committed to, trashed ones among them. An author of none is left out."""
    written: dict[str, list[UUID]] = {}
    for row in await _execute(session, _TABLES_BY_AUTHOR, {"authors": sorted(authors), "most": most}):
        written.setdefault(row.author, []).append(row.table_uuid)
    return written
