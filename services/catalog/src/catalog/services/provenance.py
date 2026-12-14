"""The catalog's provenance as rows of its database (ADR 0231): the one seam that writes and reads them.

Four tables hold it. ``provenance`` is one row a commit the catalog announced, written with the event the commit owes, so
a commit has both or neither (:func:`record`). ``provenance_links`` is one row a pair of tables one was written from,
confirmed by a commit or a clone's registration and never deleted: what a walk reads (:func:`walk`). ``provenance_declared``
is one row a pair of tables a door declared just before it filed its pending commit entry (:func:`declare`), ADR
0183's record written before the commit, so an erasure's walk (:func:`derived_to_the_last`), which reads both, finds a
commit that landed while the catalog died before announcing it. Nothing deletes a declaration: no door, commit or
reconcile pass can tell every commit that failed from one that landed with its answer lost, and a declaration deleted
for a landed commit would release an erasure wrongly. A commit that failed after declaring leaves its pair declared,
which an erasure of the input then names, the safe direction; the lineage doors read only links. ``provenance_tables``
is where each table named in them was last seen, its location's claim naming it now.

Every function runs in the session its caller's one transaction holds, and none calls the bus. A commit's links are
upserted in the order of their input's uuid, so two commits never lock links in opposite orders.
"""

from collections.abc import Sequence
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

from catalog.core.provenance_commits import Commit
from catalog.core.rows import ProvenanceRow, ProvenanceTableRow
from catalog.services import commit_rows
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path


__all__ = [
    "MAX_TABLES",
    "CommitWho",
    "Declaration",
    "Direction",
    "FoundLink",
    "SeenTable",
    "Walk",
    "WalkedTable",
    "commit_at",
    "commits_among",
    "declare",
    "derived_to_the_last",
    "first_declared",
    "link_clone",
    "link_clone_from_thread",
    "links_among",
    "record",
    "recorded_since",
    "seen",
    "walk",
]

#: The most tables one walk answers: a walk that reaches more says it is incomplete.
MAX_TABLES: Final = 500

#: Which way a walk goes: to what a table was written from, or to what was written from it.
type Direction = Literal["upstream", "downstream"]


class SeenTable(BaseModel):
    """A table as provenance names it: its uuid, the name it was recorded under, and where it lives when known."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    name: str
    location: str | None = None


async def _execute(session: AsyncSession, statement: Any, params: dict[str, Any]) -> Any:  # noqa: ANN401 — a textual statement and its result
    return await (await session.connection()).execute(statement, params)


async def _see(session: AsyncSession, tables: Sequence[SeenTable]) -> None:
    """Record where each of ``tables`` was seen: its name, and its location where one is given; a row that already says
    so is left as it is."""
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
    """Record that a commit of ``output`` about to be made declares it read ``inputs``: each pair neither declared nor
    confirmed yet, and where each table was seen. A pipeline that runs again declares nothing new."""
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
    """Record ``commit`` in ``session``'s transaction, the one that owes its event: its row, each link it confirms, and
    where each table was seen. Every statement is idempotent, so the commit
    reconcile records a commit its door recorded already, and changes nothing."""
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
    """Record that the registered shallow clone ``clone`` reads through ``sources``: links confirmed by the registration,
    which no version commit declares, so they name no commit."""
    if not sources:
        return
    await _execute(session, _CLONE_LINK, {"out_table": clone.uuid, "sources": sorted({source.uuid for source in sources})})
    await _see(session, [clone, *sources])


def link_clone_from_thread(database: Database, *, clone: SeenTable, sources: Sequence[SeenTable]) -> None:
    """:func:`link_clone` in a transaction of its own, from a worker thread, on the loop of the request that started it.

    Raises:
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused a statement.
    """

    async def linked() -> None:
        async with database.writing() as session:
            await link_clone(session, clone=clone, sources=sources)

    anyio.from_thread.run(linked)


class Declaration:
    """What one door declares of the commit it is about to make: the inputs its run names, written just before each
    attempt of that commit files its pending entry.

    Args:
        database: The catalog's database.
        inputs: The tables the commit declares it read.
    """

    def __init__(self, database: Database, *, inputs: Sequence[SeenTable]) -> None:
        self._database = database
        self._inputs = list(inputs)

    @property
    def inputs(self) -> list[SeenTable]:
        """The tables the commit declares it read."""
        return list(self._inputs)

    async def declare(self, output: SeenTable) -> None:
        """Declare the inputs for a commit of ``output``, in a transaction of its own, before the commit can land. An
        attempt that declares again writes nothing new.

        Raises:
            ServiceUnavailableError: The database did not answer: the commit is refused.
            InternalError: The database refused a statement.
        """
        if not self._inputs:
            return
        async with self._database.filing() as session:
            await declare(session, output=output, inputs=self._inputs)

    def declare_from_thread(self, output: SeenTable) -> None:
        """:meth:`declare`, from the worker thread a commit is made on, on the request's event loop."""
        anyio.from_thread.run(partial(self.declare, output))


class WalkedTable(BaseModel):
    """A table a walk reached, at the fewest links from where it started."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    depth: int


class Walk(BaseModel):
    """The tables a walk reached within its depth, at most :data:`MAX_TABLES`, and whether more lie beyond."""

    model_config = ConfigDict(frozen=True)

    tables: list[WalkedTable]
    beyond: bool


#: One step of an upstream walk: the tables the frontier was written from that the walk has not met, at most ``limit``.
_UPSTREAM_STEP: Final = text(
    "SELECT DISTINCT in_table AS tbl FROM rask.provenance_links WHERE out_table = ANY(CAST(:frontier AS uuid[])) "
    "AND NOT in_table = ANY(CAST(:met AS uuid[])) ORDER BY tbl LIMIT :limit"
)
#: One step of a downstream walk: the tables written from the frontier that the walk has not met, at most ``limit``.
_DOWNSTREAM_STEP: Final = text(
    "SELECT DISTINCT out_table AS tbl FROM rask.provenance_links WHERE in_table = ANY(CAST(:frontier AS uuid[])) "
    "AND NOT out_table = ANY(CAST(:met AS uuid[])) ORDER BY tbl LIMIT :limit"
)


async def _step(session: AsyncSession, direction: Direction, *, frontier: Sequence[UUID], met: set[UUID], limit: int) -> list[UUID]:
    statement = _UPSTREAM_STEP if direction == "upstream" else _DOWNSTREAM_STEP
    rows = await _execute(session, statement, {"frontier": list(frontier), "met": list(met), "limit": limit})
    return [row.tbl for row in rows]


#: One step of an erasure's walk: the tables a commit confirmed, or a door declared, written from the frontier. A
#: declaration counts before its commit settles, since a table it names may hold the subject already. Only the frontier
#: is sent: each level reads the links out of it through the indexes on the input, whatever the walk has met.
_DERIVED_STEP: Final = text(
    "SELECT out_table AS tbl FROM rask.provenance_links WHERE in_table = ANY(CAST(:frontier AS uuid[])) "
    "UNION SELECT out_table FROM rask.provenance_declared WHERE in_table = ANY(CAST(:frontier AS uuid[]))"
)


async def derived_to_the_last(session: AsyncSession, start: UUID) -> list[WalkedTable]:
    """Every table written from ``start``, or from a table written from it, to the last one, nearest first, each once; the
    start is never in its own answer.

    A link a commit confirmed and an input a door declared before a commit are both followed: a superset is the
    direction an erasure needs. Breadth first, one query a level over the frontier alone, the tables already met
    left out here, so a level's work is the links out of its frontier.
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
    """When each of ``tables`` was first declared written from one of ``inputs``: the earliest of a confirmed link's first
    declaration and a standing declaration's time, for those any names."""
    if not tables or not inputs:
        return {}
    rows = await _execute(session, _FIRST_DECLARED, {"tables": sorted(set(tables)), "inputs": sorted(set(inputs))})
    return {row.out_table: row.at for row in rows}


async def walk(session: AsyncSession, start: UUID, *, direction: Direction, depth: int) -> Walk:
    """The tables ``direction`` of ``start`` within ``depth`` links, nearest first; the start is never in its own answer.

    Breadth first, one query a level, each limited to the room the answer has left, so a walk stops when its answer is
    full; it looks one step further only to learn whether more lies beyond the depth asked or past :data:`MAX_TABLES`.
    """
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
    """A link between two tables, and the newest commit that declared it with what that commit named of its input."""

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
    """Every link between two of ``tables``, each with the newest commit that declared it."""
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
    """Where each of ``tables`` was last seen, for those provenance names: one array bind, as an erasure's walk names every
    table derived from its source, with no bound."""
    if not tables:
        return {}
    rows = await session.exec(select(ProvenanceTableRow).where(col(ProvenanceTableRow.table_uuid) == any_(literal(sorted(set(tables)), ARRAY(Uuid)))))
    return {row.table_uuid: SeenTable(uuid=row.table_uuid, name=row.name, location=row.location) for row in rows}


async def commit_at(session: AsyncSession, table: UUID, *, ref: str | None, incarnation: str, version: int) -> ProvenanceRow | None:
    """The commit of ``version`` on ``ref`` (``None``: main) of ``table`` in ``incarnation`` (``""`` on main), one lookup
    by the row's key: a branch created again under its name numbers its versions again, so the caller names the
    incarnation it means. ``None`` where none is recorded."""
    rows = await session.exec(
        select(ProvenanceRow).where(
            col(ProvenanceRow.table_uuid) == table,
            col(ProvenanceRow.ref) == (ref or ""),
            col(ProvenanceRow.incarnation) == (incarnation if ref else ""),
            col(ProvenanceRow.version) == version,
        )
    )
    return rows.first()


#: The commits of one table recorded since a time: one range of the index on ``(table_uuid, recorded_at)`` (revision
#: 0010), which carries the three columns answered, so neither the key's other columns nor the heap are read for them.
_RECORDED_SINCE: Final = text("SELECT ref, incarnation, version FROM rask.provenance WHERE table_uuid = :table AND recorded_at >= :since")

#: Which of some versions of one ref are recorded: one probe of the primary key ``(table_uuid, ref, incarnation,
#: version)`` per version asked. The ``LIMIT`` inside the lateral subquery leaves the planner no other shape than a nested
#: loop over the asked versions with the key's four columns as its index condition, under a custom plan and the generic
#: plan a prepared statement settles on alike, so its cost is the versions asked and never the table's history. A plain
#: ``version = ANY(:versions)`` lets a generic plan read the table's whole history through ``(table_uuid,
#: recorded_at)``: measured on Postgres 19.0 with a 300,000-row table, 3,485 buffers per ref against 25 for 8 versions here.
_RECORDED_AMONG: Final = text(
    "SELECT asked.version FROM unnest(CAST(:versions AS bigint[])) AS asked(version) CROSS JOIN LATERAL"
    " (SELECT 1 FROM rask.provenance AS p WHERE p.table_uuid = :table AND p.ref = :ref AND p.incarnation = :incarnation"
    " AND p.version = asked.version LIMIT 1) AS hit"
)


class CommitWho(BaseModel):
    """Who made one commit the catalog recorded: its author and the run that names it, each where it is recorded."""

    model_config = ConfigDict(frozen=True)

    author: str | None = None
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None


#: The commits recorded for some versions of one ref: one probe of the primary key a version asked, the lateral
#: ``LIMIT`` holding the plan to that shape under a generic plan too (:data:`_RECORDED_AMONG`).
_COMMITS_AMONG: Final = text(
    "SELECT asked.version, hit.author, hit.run_id, hit.job_namespace, hit.job FROM unnest(CAST(:versions AS bigint[])) AS asked(version)"
    " CROSS JOIN LATERAL (SELECT p.author, p.run_id, p.job_namespace, p.job FROM rask.provenance AS p WHERE p.table_uuid = :table"
    " AND p.ref = :ref AND p.incarnation = :incarnation AND p.version = asked.version LIMIT 1) AS hit"
)


async def commits_among(session: AsyncSession, table: UUID, *, versions: Sequence[int]) -> dict[int, CommitWho]:
    """Who made each of ``versions`` of ``table``'s main, for those the catalog recorded: one statement, whatever the number
    of versions asked. Main is the ref ``""`` in the incarnation ``""``, so no branch's version of the same number answers
    for it."""
    if not versions:
        return {}
    rows = await _execute(session, _COMMITS_AMONG, {"table": table, "ref": "", "incarnation": "", "versions": list(versions)})
    return {int(row.version): CommitWho(author=row.author, run_id=row.run_id, job_namespace=row.job_namespace, job=row.job) for row in rows}


async def recorded_since(session: AsyncSession, table: UUID, *, since: datetime) -> frozenset[tuple[str, int]]:
    """Each commit of ``table`` the catalog recorded at or after ``since``, as the ref's key a commit's mark is kept under
    (`catalog.services.commit_rows.ref_key`) and its version.

    ``since`` is judged against ``recorded_at``, the database's own clock when the row was written, never the commit's
    time, which its writer stamped on its own clock: a row is recorded after its commit lands, so a commit the store
    stamped inside a window has its row recorded inside it, whatever the writer's clock said.
    """
    rows = await _execute(session, _RECORDED_SINCE, {"table": table, "since": since})
    return frozenset((commit_rows.ref_key(row.ref or None, row.incarnation or None), int(row.version)) for row in rows)


async def recorded_among(session: AsyncSession, table: UUID, *, branch: str | None, branch_identifier: str | None, versions: Sequence[int]) -> frozenset[int]:
    """Which of ``versions`` of ``table``'s ref ``branch`` (``None`` for main) at incarnation ``branch_identifier`` the
    catalog recorded, whenever it recorded them: one statement, whatever the number of versions asked."""
    if not versions:
        return frozenset()
    params = {"table": table, "ref": branch or "", "incarnation": branch_identifier or "", "versions": list(versions)}
    rows = await _execute(session, _RECORDED_AMONG, params)
    return frozenset(int(row.version) for row in rows)
