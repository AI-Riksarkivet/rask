"""The release of the tags and branches that keep an erased subject's rows, once a grace period has passed (ADR 0138).

Each pinning tag is deleted, and each pinning branch, with every branch cut from it, is deleted and recreated from main's
head. The commits of those branches are lost. No door cancels or extends a release.

The plan, with the parent and version each branch comes back at, is recorded before any ref is deleted, so a later tick
finishes what a stopped one left. A release is claimed for `request_lease.LEASE` on the database's clock, and a tick whose
claim was taken over writes nothing more to its row. The erasure's predicate is never stored here: it names the subject.
"""

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from functools import partial
from typing import Final, Literal

import lance
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SkipValidation
from sqlalchemy import ColumnElement, delete, exists, func, literal, or_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import ErasureObligationRow
from catalog.core.rows import ErasureReleaseRow as Row
from catalog.core.version_retention import recorded_branch
from catalog.services.erasure import Pin
from catalog.services.request_lease import LEASE
from catalog.services.tables.versions import identifier_of, tag_incarnation
from lakehouse.database import Database
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

#: The most releases one tick reads; what is left is due on the next.
BATCH: Final = 100


type RefAction = Literal["table_tag_deleted", "table_branch_deleted", "table_branch_created"]
type ReleasePhase = Literal["pending", "deleting", "recreating"]


class Recreate(BaseModel):
    """Where one branch of a released subtree comes back."""

    model_config = ConfigDict(extra="forbid")

    branch: str
    #: The branch it is recreated from, or None for main.
    parent: str | None
    version: int


class ReleaseRecord(BaseModel):
    """One scheduled release, as its row holds it."""

    model_config = ConfigDict(extra="forbid")

    #: Its obligation's id.
    release_id: str
    #: The table's name when the erasure was asked of it.
    table: str
    table_uuid: str
    #: The dataset root the erasure ran on. The release acts on it even if the table's name resolves elsewhere later.
    location: str
    requested_by: str | None
    notified: list[str]
    #: The pins, each `tag:<name>` or `branch:<name>`.
    refs: list[str] = Field(min_length=1)
    due_at: datetime
    phase: ReleasePhase = "pending"
    #: Recorded before any delete: the tags to delete, and the branches to recreate, parents first.
    tags: list[str] = Field(default_factory=list)
    plan: list[Recreate] = Field(default_factory=list)
    last_error: str = ""
    #: The tick holding it, and since when on the database's clock.
    claimed_by: str | None = None
    claimed_since: datetime | None = None

    def change(self, action: RefAction, extra: dict[str, JsonValue], *, incarnation: str | None = None) -> RefChange:
        """One ref this release changes on its table."""
        return RefChange(action=action, table=self.table, table_uuid=self.table_uuid, location=self.location, extra=extra, incarnation=incarnation)


class RefChange(BaseModel):
    """One ref the release changes, as its event reports it."""

    action: RefAction
    #: The table's name when the release was scheduled.
    table: str
    table_uuid: str
    location: str
    extra: dict[str, JsonValue]
    #: What tells a deleted ref from one created again under its name: a tag's `created_at`, a branch's last identifier.
    incarnation: str | None = None

    @property
    def ref(self) -> str:
        """The tag or branch it changes."""
        return str(self.extra["tag"] if self.action == "table_tag_deleted" else self.extra["branch"])


class Prepared(BaseModel):
    """A release the tick `token` holds, its plan recorded and its table open."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    claimed: ReleaseRecord
    dataset: SkipValidation[lance.LanceDataset]
    token: str


def new_release(
    pins: Sequence[Pin],
    *,
    release_id: str,
    table: str,
    table_uuid: str,
    location: str,
    requested_by: str | None,
    notified: list[str],
    due_at: datetime,
) -> ReleaseRecord:
    """The release of everything `pins` names. `release_id` is the erasure obligation's id."""
    return ReleaseRecord(
        release_id=release_id,
        table=table,
        table_uuid=table_uuid,
        location=location,
        requested_by=requested_by,
        notified=notified,
        refs=[pin.ref for pin in pins],
        due_at=due_at,
    )


def _record(row: Row) -> ReleaseRecord:
    return ReleaseRecord(
        release_id=row.obligation.hex,
        table=row.table_name,
        table_uuid=str(row.table_uuid),
        location=row.location,
        requested_by=row.requested_by,
        notified=list(row.notified),
        refs=list(row.refs),
        due_at=row.due_at,
        phase=row.phase,
        tags=list(row.tags),
        plan=[Recreate.model_validate(step) for step in row.plan],
        last_error=row.last_error,
        claimed_by=row.claimed_by,
        claimed_since=row.claimed_since,
    )


async def schedule(session: AsyncSession, record: ReleaseRecord) -> None:
    """Write `record` in `session`'s transaction, which must be the one that releases its obligation and owes the notices.

    Otherwise people could be told of a release nothing performs, or an obligation released with its pins left standing.
    """
    session.add(
        Row(
            obligation=uuid.UUID(record.release_id),
            table_uuid=uuid.UUID(record.table_uuid),
            table_name=record.table,
            location=record.location,
            requested_by=record.requested_by,
            notified=record.notified,
            refs=record.refs,
            due_at=record.due_at,
        )
    )
    await session.flush()


async def in_flight(session: AsyncSession, table_uuid: str) -> bool:
    """Whether the table has an open erasure obligation or a release not yet finished, both read at one instant."""
    key = uuid.UUID(table_uuid)
    # The state is a literal because Postgres uses the partial index `erasure_obligations_open_on` (`state = 'open'`) in a
    # generic plan only for a constant. With a bound parameter it scans every obligation.
    open_obligation = exists().where(col(ErasureObligationRow.table_uuid) == key, col(ErasureObligationRow.state) == literal("open", literal_execute=True))
    standing_release = exists().where(col(Row.table_uuid) == key)
    found = await session.exec(select(or_(open_obligation, standing_release)))
    return bool(found.one())


def erasure_in_flight(database: Database, table_uuid: str) -> bool:
    """`in_flight`, blocking.

    While it is true no deleted branch of the table may be restored: the branch may hold the erased rows, and the erasure
    does not look at it.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(in_flight, table_uuid=table_uuid))


def completion_bound(due_at: datetime, cleanup_window_days: int) -> str:
    """When the erased bytes can leave storage, in words. The release is the first of four conditions."""
    return (
        f"the subject's bytes leave storage only after all of: the pins named in refs are released at {due_at.isoformat()}; "
        "compaction rewrites the fragments that hold the subject, since a delete leaves its rows in their data files behind a deletion "
        "file; every index over an erased column is rebuilt from the rewritten data; and the version holding the subject is superseded "
        f"and older than the maintenance cleanup window ({cleanup_window_days} days, or the table's retention_days policy). Until that "
        "cleanup runs, restoring a retained pre-erasure version brings the rows back"
    )


def _claimable() -> ColumnElement[bool]:
    return or_(col(Row.claimed_by).is_(None), col(Row.claimed_since) <= func.clock_timestamp() - LEASE)


async def due(session: AsyncSession, *, now: datetime, limit: int = BATCH) -> list[ReleaseRecord]:
    """Up to `limit` releases due at `now` that no live claim holds.

    The least recently attempted come first, so that one that keeps failing holds back no other. Among equals the earliest
    due comes first. `now` is read from the catalog's clock, on which each due time was set. Claims expire on the
    database's clock.
    """
    order = (col(Row.attempted_at).asc().nulls_first(), col(Row.due_at), col(Row.obligation))
    found = await session.exec(select(Row).where(col(Row.due_at) <= now, _claimable()).order_by(*order).limit(limit))
    return [_record(row) for row in found.all()]


async def _attempted(session: AsyncSession, *, release_id: str) -> None:
    await session.exec(update(Row).where(col(Row.obligation) == uuid.UUID(release_id)).values(attempted_at=func.clock_timestamp()))


def attempting(database: Database, record: ReleaseRecord) -> None:
    """Record the attempt on `record`, which moves it behind the others in `due`. Call it before acting on it. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    database.write_blocking(partial(_attempted, release_id=record.release_id))


class ReleaseLostError(Exception):
    """Another tick holds the release, or finished it."""


class BytesGoneError(Exception):
    """No object is left at the release's location, so nothing pins the subject and the release was ended."""


def _open(location: str, storage_options: StorageOptions) -> lance.LanceDataset | None:
    """The table at `location` on a fresh session, or `None` when no object is left there.

    After a failed open the location is listed, because Lance's error is the same whether all files are gone or only the
    manifests (pylance 15.0.0).

    Raises:
        ValueError: Objects are left there, but they do not open as a table.
        OSError: The same, or the store did not answer.
    """
    try:
        return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())
    except ValueError, OSError:
        if any(True for _ in stored_objects.iter_under(store_place(location), storage_options)):
            raise
        return None


def prepare(database: Database, record: ReleaseRecord, *, token: str, storage_options: StorageOptions) -> Prepared:
    """Claim the release `record` for the tick `token` and record its plan, before any ref changes. Blocking.

    The plan is made from the row the claim returns: another tick may have added branches to it since `record` was read,
    and those would otherwise stay deleted. Where a table holds the location, the caller holds its history against a
    cleanup, which could delete the version the branches are recreated at.

    Raises:
        ReleaseLostError: Another tick holds the release, or finished it.
        BytesGoneError: No object is left at its location. The release was ended.
        ValueError: The table does not open. The claim stands until `hand_back`.
        OSError: The same, or the store did not answer.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.write_blocking(partial(_take_over, release_id=record.release_id, token=token))
    if held is None:
        raise ReleaseLostError
    dataset = _open(held.location, storage_options)
    if dataset is None:
        if not database.write_blocking(partial(_finish, release_id=held.release_id, token=token)):
            raise ReleaseLostError
        raise BytesGoneError
    tags, plan = _plan(dataset, held) if held.phase != "recreating" else (held.tags, held.plan)
    claimed = _claimed(held, tags=tags, plan=plan)
    if not database.write_blocking(partial(_record_plan, claimed=claimed, token=token)):
        raise ReleaseLostError
    return Prepared(claimed=claimed, dataset=dataset, token=token)


def coming(prepared: Prepared) -> list[RefChange]:
    """Each ref `perform` would change as the table stands now, with the incarnation each deletion removes. Blocking."""
    record, dataset = prepared.claimed, prepared.dataset
    changes: list[RefChange] = []
    present = dict(dataset.branches.list() or {})
    if record.phase == "deleting":
        listed = dataset.tags.list() or {}
        changes += [
            record.change("table_tag_deleted", {"tag": tag, "release_id": record.release_id}, incarnation=tag_incarnation(listed[tag]))
            for tag in record.tags
            if tag in listed
        ]
        changes += [
            record.change("table_branch_deleted", {"branch": step.branch, "release_id": record.release_id}, incarnation=identifier_of(present[step.branch]))
            for step in reversed(record.plan)
            if step.branch in present
        ]
        present = {}
    changes += [_recreated(record, step) for step in record.plan if step.branch not in present]
    return changes


def perform(database: Database, prepared: Prepared) -> list[RefChange]:
    """Delete and recreate the refs `prepared` planned, and answer those it changed. Blocking.

    Raises:
        ReleaseLostError: Another tick took the release over; it recreates the branches deleted here.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    claimed, dataset = prepared.claimed, prepared.dataset
    changes: list[RefChange] = []
    if claimed.phase == "deleting":
        changes += _delete(dataset, claimed)
        claimed = claimed.model_copy(update={"phase": "recreating"})
        if not database.write_blocking(partial(_advance, release_id=claimed.release_id, phase="recreating", token=prepared.token)):
            raise ReleaseLostError
    changes += _recreate(dataset, claimed)
    return changes


def finish(database: Database, prepared: Prepared) -> None:
    """Delete the row of the release `prepared`, whose refs are released. Blocking.

    Raises:
        ReleaseLostError: Another tick took the release over since.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    claimed = prepared.claimed
    if not database.write_blocking(partial(_finish, release_id=claimed.release_id, token=prepared.token)):
        raise ReleaseLostError
    log.info(
        "erasure_release_done",
        extra={"release": claimed.release_id, "table": claimed.table, "tags": claimed.tags, "branches": [step.branch for step in claimed.plan]},
    )


def _plan(dataset: lance.LanceDataset, record: ReleaseRecord) -> tuple[list[str], list[Recreate]]:
    """The tags to delete and the branches to recreate, parents first, read from the table as it stands now.

    Lance refuses to delete a branch that a tag names or another branch is cut from, so both join the plan.
    """
    forks = {str(name): recorded_branch(meta.get("parent_branch")) for name, meta in (dataset.branches.list() or {}).items()}
    named = {ref.split(":", 1)[1] for ref in record.refs if ref.startswith("branch:")} | {step.branch for step in record.plan}
    subtree = {name for name in named if name in forks}
    frontier = list(subtree)
    while frontier:
        parent = frontier.pop()
        children = {name for name, fork in forks.items() if fork == parent} - subtree
        subtree |= children
        frontier.extend(children)
    listed = dataset.tags.list() or {}
    tags = sorted(
        {ref.split(":", 1)[1] for ref in record.refs if ref.startswith("tag:")}
        | set(record.tags)
        | {str(name) for name, meta in listed.items() if recorded_branch(meta.get("branch")) in subtree}
    )
    head = int(dataset.version)
    top_down = sorted(subtree, key=lambda name: (_depth(name, forks, subtree), name))
    return [tag for tag in tags if tag in listed], [
        Recreate(branch=name, parent=forks[name] if forks[name] in subtree else None, version=head) for name in top_down
    ]


def _depth(name: str, forks: dict[str, str | None], subtree: set[str]) -> int:
    depth, parent = 0, forks.get(name)
    while parent is not None and parent in subtree and depth <= len(subtree):
        depth, parent = depth + 1, forks.get(parent)
    return depth


def _claimed(record: ReleaseRecord, *, tags: list[str], plan: list[Recreate]) -> ReleaseRecord:
    """`record` with `tags` and `plan` recorded, or added to what an earlier tick recorded."""
    if record.phase == "pending":
        return record.model_copy(update={"phase": "deleting", "tags": tags, "plan": plan})
    if record.phase == "recreating":
        return record
    # A branch or tag made in the subtree since the plan was recorded would make Lance refuse a delete on every tick, so it
    # joins the plan. It comes back at the recorded head, as its parent does.
    recorded = {step.branch for step in record.plan}
    version = record.plan[0].version if record.plan else None
    newcomers = [step if version is None else step.model_copy(update={"version": version}) for step in plan if step.branch not in recorded]
    return record.model_copy(update={"tags": sorted({*record.tags, *tags}), "plan": [*record.plan, *newcomers]})


async def _take_over(session: AsyncSession, *, release_id: str, token: str) -> ReleaseRecord | None:
    """Claim the release for the tick `token`: the row as it then stands, or `None` when it is gone or another tick holds it."""
    taken = await session.exec(
        update(Row)
        .where(col(Row.obligation) == uuid.UUID(release_id), _claimable())
        .values(claimed_by=token, claimed_since=func.clock_timestamp())
        .returning(Row)
    )
    row = taken.scalars().first()
    return None if row is None else _record(row)


async def _record_plan(session: AsyncSession, *, claimed: ReleaseRecord, token: str) -> bool:
    """Record the phase, tags and plan of `claimed`; `False` when the tick `token` no longer holds the release."""
    recorded = await session.exec(
        update(Row)
        .where(col(Row.obligation) == uuid.UUID(claimed.release_id), col(Row.claimed_by) == token)
        .values(phase=claimed.phase, tags=claimed.tags, plan=[step.model_dump(mode="json") for step in claimed.plan])
        .returning(col(Row.obligation))
    )
    return recorded.first() is not None


async def _advance(session: AsyncSession, *, release_id: str, phase: ReleasePhase, token: str) -> bool:
    moved = await session.exec(
        update(Row).where(col(Row.obligation) == uuid.UUID(release_id), col(Row.claimed_by) == token).values(phase=phase).returning(col(Row.obligation))
    )
    return moved.first() is not None


async def _finish(session: AsyncSession, *, release_id: str, token: str) -> bool:
    gone = await session.exec(delete(Row).where(col(Row.obligation) == uuid.UUID(release_id), col(Row.claimed_by) == token).returning(col(Row.obligation)))
    return gone.first() is not None


async def _handed_back(session: AsyncSession, *, release_id: str, token: str, error: str) -> None:
    await session.exec(
        update(Row)
        .where(col(Row.obligation) == uuid.UUID(release_id), or_(col(Row.claimed_by).is_(None), col(Row.claimed_by) == token))
        .values(claimed_by=None, claimed_since=None, last_error=error[:512])
    )


def hand_back(database: Database, release_id: str, *, token: str, error: str) -> None:
    """Record the class of the error the tick `token` failed with and end its claim, so the next tick need not wait for the lease.

    A release another tick holds is left alone. A failure here is logged and not raised.
    """
    try:
        database.write_blocking(partial(_handed_back, release_id=release_id, token=token, error=error))
    except Exception as exc:  # noqa: BLE001 — the claim then simply runs out
        log.warning("erasure_release_hand_back_failed", extra={"release": release_id, "error_type": type(exc).__name__})


def _delete(dataset: lance.LanceDataset, record: ReleaseRecord) -> list[RefChange]:
    """Delete every planned tag, then every branch, children first. One already gone is skipped."""
    changes: list[RefChange] = []
    listed = dataset.tags.list() or {}
    for tag in record.tags:
        if tag in listed:
            dataset.tags.delete(tag)
            changes.append(record.change("table_tag_deleted", {"tag": tag, "release_id": record.release_id}, incarnation=tag_incarnation(listed[tag])))
    branches = dataset.branches.list() or {}
    for step in reversed(record.plan):
        if step.branch in branches:
            dataset.branches.delete(step.branch)
            changes.append(
                record.change(
                    "table_branch_deleted", {"branch": step.branch, "release_id": record.release_id}, incarnation=identifier_of(branches[step.branch])
                )
            )
    return changes


def _recreate(dataset: lance.LanceDataset, record: ReleaseRecord) -> list[RefChange]:
    """Create every planned branch at its recorded reference, parents first. One already back is skipped."""
    changes: list[RefChange] = []
    present = set(dataset.branches.list() or {})
    for step in record.plan:
        if step.branch in present:
            continue
        dataset.create_branch(step.branch, reference=(step.parent, step.version))
        present.add(step.branch)
        changes.append(_recreated(record, step))
    return changes


def _recreated(record: ReleaseRecord, step: Recreate) -> RefChange:
    extra: dict[str, JsonValue] = {"branch": step.branch, "parent_branch": step.parent, "parent_version": step.version, "release_id": record.release_id}
    return record.change("table_branch_created", extra)
