"""The release of what pins an erasure's residual, a grace period after the people it costs were told ([[LH-178]]).

ADR 0138 (owner decision D4): when an erasure finds a tag or a branch keeping a version that holds the subject
(``ErasureReport.pinned_by``), the requester and the table's owners are told, and when the grace period ends
every pinning tag is deleted and every pinning branch, with its descendants, is deleted and recreated at main's
head. There is no door that cancels or extends it: an erasure that can be blocked is not an erasure.

**THE RELEASE IS DURABLE STATE WITH A DUE TIME, not a timer.** One row per release (``rask.erasure_releases``, ADR 0230
§1), under its obligation's row and written in the transaction that releases the obligation and owes each person's notice
(:func:`schedule`), so nobody is told of a release nothing will perform, and no obligation is released with its pins left
unscheduled. The tick reads what is due by ``due_at`` (:func:`release_due`). A restart loses nothing, and a tick that
comes late releases late, which costs only time.

**WHERE EACH BRANCH COMES BACK IS RECORDED BEFORE ANY BRANCH GOES.** A branch has no update operation, so its
only release is delete-and-recreate (``lance_docs/ns_catalog/namespace/operations/index.md``), and the two
cannot be one commit. The tick that claims a release writes the plan, each branch with the ``(parent,
version)`` it is recreated at, before it deletes anything, and moves the record to ``recreating`` once the
deletes are done. A tick that dies anywhere is finished by a later one from the record, at the recorded
reference, whatever main has done since.

**THE SUBTREE IS READ AGAIN WHEN THE RELEASE RUNS, and on every resumed tick until its deletes are done.** Lance refuses to delete a branch another branch is cut
from or a tag names (measured on pylance 12.0.0, ``prototypes/lance-erasure-and-commit-door/a1_child_branches.py`` on branch ``prototype/lance-erasure-and-commit-door``),
so a branch cut from a pinning branch during the grace period goes with it, as do the tags on any branch of
the subtree. Leaf-first deletes, top-down recreates: each pinning root from main's head, each descendant from
its recreated parent (``a1b_child_branch_release.py``). The descendants' own commits are lost; their owners had
the grace period to copy them out (owner, 2026-10-10).

**ONE CLAIM PER RELEASE ACROSS REPLICAS.** A tick that outlasts its window can overlap the next on another replica, so
a tick TAKES A RELEASE OVER before it plans: one statement that lands only on a row held by nobody or by a tick whose
claim is older than a request's lease on the database's clock (:data:`catalog.services.request_lease.LEASE`), the one
clock every replica shares, and answers the row as the last tick left it, which the plan is made from. Every later write
of the tick, and the row's delete, lands only while it holds the claim, so a tick that was taken over changes nothing
more of the row. The Lance work runs outside any transaction: the
claim, not a lock, holds the release while the refs change.

**THE PREDICATE IS NEVER STORED.** It names the subject, and a release row would be one more place the identifier is
written ([[LH-281]]). The release needs only the refs, which ``pinned_by`` names.
"""

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SkipValidation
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
    #: The table's name when the erasure was asked of it, for the log.
    table: str
    #: The table's uuid (ADR 0173 §8): the events name the table by it, and by its name when the release runs.
    table_uuid: str
    #: The dataset root the erasure ran on: the release acts on these bytes whatever the id resolves to later.
    location: str
    requested_by: str | None
    notified: list[str]
    #: ``pinned_by``'s refs as the erasure named them: tags, then branches deepest first.
    refs: list[str] = Field(min_length=1)
    due_at: datetime
    phase: ReleasePhase = "pending"
    #: Recorded by the claiming tick before any delete: the tags it deletes, and the branches top-down.
    tags: list[str] = Field(default_factory=list)
    plan: list[Recreate] = Field(default_factory=list)
    last_error: str = ""
    #: The tick holding it, and since when on the database's clock.
    claimed_by: str | None = None
    claimed_since: datetime | None = None

    def change(self, action: RefAction, extra: dict[str, Any], *, incarnation: str | None = None) -> RefChange:
        """The event-to-be of one ref this release changes on its table."""
        return RefChange(action=action, table=self.table, table_uuid=self.table_uuid, location=self.location, extra=extra, incarnation=incarnation)


class _Dataset(Protocol):
    """The pylance surface a release uses."""

    @property
    def version(self) -> int: ...
    @property
    def branches(self) -> Any: ...
    @property
    def tags(self) -> Any: ...
    def create_branch(self, branch: str, reference: Any = None, storage_options: Any = None, **kwargs: Any) -> Any: ...


class RefChange(BaseModel):
    """One ref the release changes, for the untargeted ref-plane event the matching door would emit."""

    action: RefAction
    #: The release's table, as it was named when the release was scheduled; the tick names it as it is named now.
    table: str
    table_uuid: str
    location: str
    extra: dict[str, Any]
    #: The incarnation a deleted ref was (a tag's ``created_at``, a branch's ``branch_identifier``): what its deletion's
    #: announcement is judged by, so a ref created again under the name since leaves the deletion landed.
    incarnation: str | None = None

    @property
    def ref(self) -> str:
        """The tag or branch it changes."""
        return str(self.extra["tag"] if self.action == "table_tag_deleted" else self.extra["branch"])


class Prepared(BaseModel):
    """A release a tick holds, its plan recorded and its table open: what it is about to change."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    claimed: ReleaseRecord
    dataset: SkipValidation[_Dataset]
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
    """The release of everything ``pins`` names, under ``release_id``: the erasure obligation's own id, whose release it
    is."""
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
    """Write ``record`` under its obligation's row, in ``session``'s transaction: the one that releases the obligation."""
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
    """Whether an erasure of the table ``table_uuid`` is recorded and not finished: an obligation no verification has
    settled, or a release of its pins not yet run. One statement, so both are read at one instant."""
    key = uuid.UUID(table_uuid)
    # The state is written into the statement, not bound: a generic plan proves the partial index
    # ``erasure_obligations_open_on`` (``state = 'open'``) only from a constant, and scans every obligation from a
    # parameter (measured 2026-12-05 on Postgres 16.13: an index-only scan at cost 8 against a sequential scan at 651 over
    # 20,000 obligations).
    open_obligation = exists().where(col(ErasureObligationRow.table_uuid) == key, col(ErasureObligationRow.state) == literal("open", literal_execute=True))
    standing_release = exists().where(col(Row.table_uuid) == key)
    found = await session.exec(select(or_(open_obligation, standing_release)))
    return bool(found.one())


def erasure_in_flight(database: Database, table_uuid: str) -> bool:
    """:func:`in_flight` on the catalog's database. No deleted branch of the table is restored meanwhile: its bytes may
    hold what the erasure removes, and no ref the erasure judges names them. BLOCKING IO.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(in_flight, table_uuid=table_uuid))


def completion_bound(due_at: datetime, cleanup_window_days: int) -> str:
    """When the erased bytes can leave storage, in words: the release is the first of four conditions (ADR 0138)."""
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
    """Up to ``limit`` releases due at ``now`` that no tick holds, or whose tick's claim has passed a request's lease on
    the database's clock, the earliest due first (``erasure_releases_due``). ``now`` is the catalog's clock, the one each
    due time was set on."""
    found = await session.exec(select(Row).where(col(Row.due_at) <= now, _claimable()).order_by(col(Row.due_at), col(Row.obligation)).limit(limit))
    return [_record(row) for row in found.all()]


class ReleaseLostError(Exception):
    """Another tick holds the release, or finished it."""


def prepare(database: Database, record: ReleaseRecord, *, token: str, open_location: Callable[[str], _Dataset]) -> Prepared:
    """Take the release ``record`` over for the tick ``token`` and record its plan, before any ref changes. BLOCKING IO.

    Planned from the row the claim returns, not the one the due read found: another tick may have extended the plan and
    handed the release back since, and a plan from the earlier read would leave what it added deleted. Run while the
    table's history is held for a branch create ([[LH-308]], [[LH-413]]): a branch is recreated at the version the
    release recorded, which a reclaim reading the refs before it would delete.

    Raises:
        ReleaseLostError: Another tick holds the release, or finished it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.write_blocking(partial(_take_over, release_id=record.release_id, token=token))
    if held is None:
        raise ReleaseLostError
    dataset = open_location(held.location)
    tags, plan = _plan(dataset, held) if held.phase != "recreating" else (held.tags, held.plan)
    claimed = _claimed(held, tags=tags, plan=plan)
    if not database.write_blocking(partial(_record_plan, claimed=claimed, token=token)):
        raise ReleaseLostError
    return Prepared(claimed=claimed, dataset=dataset, token=token)


def coming(prepared: Prepared) -> list[RefChange]:
    """Each ref :func:`perform` changes as the table stands now, each deletion with the incarnation it removes: what the
    tick files before the refs move. BLOCKING IO."""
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
    """Delete and recreate what ``prepared`` planned, the release moved to its recreates between; the refs it changed.
    BLOCKING IO.

    Raises:
        ReleaseLostError: Another tick took the release over since.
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
    """End the release ``prepared`` names, its refs released. BLOCKING IO.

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


def _plan(dataset: _Dataset, record: ReleaseRecord) -> tuple[list[str], list[Recreate]]:
    """The tags to delete and the branches to recreate top-down, read from the table as it stands now."""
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
    """``record`` as the tick taking it over will hold it: a pending release records ``tags`` and ``plan`` and moves to
    its deletes; one resumed between its deletes adds what was cut from or put on its subtree since."""
    if record.phase == "pending":
        return record.model_copy(update={"phase": "deleting", "tags": tags, "plan": plan})
    if record.phase == "recreating":
        return record
    # Resumed between its deletes: a branch cut from the subtree, or a tag put on it, since the plan was recorded would
    # make Lance refuse a delete on every tick, so it joins the plan. A recorded step keeps its reference, and a newcomer
    # comes back at the recorded head: being a descendant, it follows its parent.
    recorded = {step.branch for step in record.plan}
    version = record.plan[0].version if record.plan else None
    newcomers = [step if version is None else step.model_copy(update={"version": version}) for step in plan if step.branch not in recorded]
    return record.model_copy(update={"tags": sorted({*record.tags, *tags}), "plan": [*record.plan, *newcomers]})


async def _take_over(session: AsyncSession, *, release_id: str, token: str) -> ReleaseRecord | None:
    """Hold the release ``release_id`` for the tick ``token`` from now; the release as it then stands, or None when it is
    gone or another tick holds it inside a request's lease.

    One statement on the database's clock, so of two ticks that ask at once one takes it, and the taker reads the row it
    took, as the last tick to hold it left it.
    """
    taken = await session.exec(
        update(Row)
        .where(col(Row.obligation) == uuid.UUID(release_id), _claimable())
        .values(claimed_by=token, claimed_since=func.clock_timestamp())
        .returning(Row)
    )
    row = taken.scalars().first()
    return None if row is None else _record(row)


async def _record_plan(session: AsyncSession, *, claimed: ReleaseRecord, token: str) -> bool:
    """Record ``claimed``'s phase, tags and plan on the release the tick ``token`` holds; whether it still holds it."""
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
    """Record why a tick failed and end its claim, so the next tick resumes rather than waiting the lease out; a release
    another tick holds is left to it."""
    try:
        database.write_blocking(partial(_handed_back, release_id=release_id, token=token, error=error))
    except Exception as exc:  # noqa: BLE001 — the claim then simply runs out
        log.warning("erasure_release_hand_back_failed", extra={"release": release_id, "error": str(exc)})


def _delete(dataset: _Dataset, record: ReleaseRecord) -> list[RefChange]:
    """Every tag, then every branch leaf-first; one already gone is skipped, so a resumed tick converges."""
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


def _recreate(dataset: _Dataset, record: ReleaseRecord) -> list[RefChange]:
    """Every branch top-down at its recorded reference; one already back is skipped."""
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
    extra = {"branch": step.branch, "parent_branch": step.parent, "parent_version": step.version, "release_id": record.release_id}
    return record.change("table_branch_created", extra)
