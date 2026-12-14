"""Hide a deleted branch, put it back, or delete it for good ([[LH-429]], :mod:`catalog.services.hidden_branch_rows`).

A recoverable delete keeps the branch whole: its row is written owing the hide, the catalog tags the version it was cut
from, the reference file goes, and only then is the row's step cleared. A restore and a purge write their step on the row
the same way before they touch the store and delete the row after, so whatever a request cut part-way leaves is a row
owing its step, which :func:`settle` completes or undoes from the timer.

A BRANCH'S DISAPPEARANCE OR RETURN IS OWED IN THE TRANSACTION OF THE ROW WRITE THAT MAKES IT TRUE (ADR 0230 §7): the
hide's cleared step owes ``table_branch_deleted``, the restore's deleted row ``table_branch_created``, whichever of a
door, the timer or an erasure's purge writes it. The step and its event commit together or not at all, so a step that
stops, a commit whose outcome is unknown, or a process that dies before it publishes leaves the event owed, and the
catalog's relay delivers it; none is announced twice, since one row write makes it true once.

The format describes a branch as its reference file and its directory (``lance_docs/lance/format/table/branch_tag.md``)
and says nothing of a directory without its file: that Lance then lists no such branch, opens it by name all the same,
and lists it again once the file is back is measured on pylance 14.0.3.

Every function but :func:`ending` is BLOCKING IO, run on a worker thread of the app's loop (``run_in_threadpool``), on
which it publishes what it owes.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

import anyio.from_thread
import lance
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, InternalError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict

from catalog.core import branch_refs
from catalog.core.config import shared_lance_session
from catalog.core.table_objects import delete_table_object
from catalog.services import hidden_branch_rows
from catalog.services.events_owed import OwedEvent
from catalog.services.hidden_branch_rows import HiddenBranch
from catalog.services.owed_control import CatalogControl
from catalog.services.table_claims import DoorTable
from catalog.services.tables.versions import BRANCH_IDENTIFIER_KEY, identifier_of
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.lancekit import branch_layout
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError
from lakehouse.records import history_holds
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession


log = logging.getLogger(__name__)


#: What a step owes the control lane about a branch: that it is gone from every reader's view, or that it stands again.
type BranchNews = Literal["table_branch_deleted", "table_branch_created"]


class Telling(BaseModel):
    """Whom a step on a hidden branch announces its change as: the control lane, the verified caller as its OpenFGA user
    (``None`` for the catalog acting on its own, as its timer does), and the table's name and its namespace's uuid, read
    by :func:`telling` before any step runs."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    control: CatalogControl
    actor: str | None
    table_name: str | None
    namespace_uuid: str | None

    def event(self, branch: HiddenBranch, news: BranchNews) -> CatalogControlEvent:
        """The event announcing ``news`` of ``branch``, naming the incarnation it is."""
        extra: dict[str, Any] = {"branch": branch.name}
        if news == "table_branch_created":
            extra["restored"] = True
        if branch.identifier is not None:
            extra[BRANCH_IDENTIFIER_KEY] = branch.identifier
        return CatalogControlEvent(
            action=news,
            object_type="table",
            object_id=fga_ids.table_object(branch.table_uuid),
            object_name=self.table_name,
            object_uuid=branch.table_uuid,
            namespace_uuid=self.namespace_uuid,
            actor=self.actor,
            extra=extra,
        )


async def telling(control: CatalogControl, *, table_uuid: str, table_name: str | None, actor: str | None) -> Telling:
    """How steps on the table's hidden branches announce as ``actor``, with the table's namespace named ON THE LOOP, once:
    naming may read the store through the threadpool, and a step that named from its own worker thread would hold one
    token while it waited for another, which a full pool never gives."""
    named = await control.named(
        CatalogControlEvent(action="table_branch_deleted", object_type="table", object_id=fga_ids.table_object(table_uuid), object_name=table_name, actor=actor)
    )
    return Telling(control=control, actor=actor, table_name=table_name, namespace_uuid=named.namespace_uuid)


class Hiding(BaseModel):
    """What one recoverable delete stamps on every branch it hides, and whom it announces each as."""

    model_config = ConfigDict(frozen=True)

    dropped_by: str
    dropped_at: datetime
    expires_at: datetime
    telling: Telling


#: What :func:`settle` did with a row a request left owing its step.
type Settled = Literal["kept", "restored", "undone", "ended", "purged", "gone"]


def _written(
    database: Database,
    write: Callable[[AsyncSession], Awaitable[bool]],
    *,
    of: HiddenBranch,
    landed: Callable[[HiddenBranch | None], bool],
    telling: Telling,
    news: BranchNews | None,
) -> bool:
    """``write``'s answer, a row update of ``of``'s, with ``news`` of it owed in the same transaction where the write
    took the row, then published; a commit whose outcome is unknown is read back and judged by ``landed`` on the row as
    it stands, and one that landed carries its event owed, which the catalog's relay delivers.

    Raises:
        CommitOutcomeUnknownError: The commit's outcome is unknown and the row did not show it landed; the step stays
            owed, and the timer settles it.
        ServiceUnavailableError: The catalog's database did not answer, or the event cannot be signed; nothing applied.
    """
    event = None if news is None else telling.event(of, news)

    async def change(session: AsyncSession) -> tuple[bool, OwedEvent | None]:
        if not await write(session):
            return False, None
        return True, None if event is None else await telling.control.owe(session, event)

    try:
        done, owed = database.write_blocking(change)
    except CommitOutcomeUnknownError:
        if landed(database.read_blocking(partial(hidden_branch_rows.get, table_uuid=of.table_uuid, name=of.name))):
            return True
        raise
    if owed is not None:
        anyio.from_thread.run(telling.control.send, owed)
    return done


def _ended(row: HiddenBranch | None) -> bool:
    return row is None


def _settled(row: HiddenBranch | None) -> bool:
    return row is not None and row.owed_step is None


def _cut_from(hidden: HiddenBranch) -> int | tuple[str, int]:
    """The reference of the version ``hidden`` was cut from, as pylance takes one."""
    return hidden.parent_version if hidden.parent_branch is None else (hidden.parent_branch, hidden.parent_version)


def hide(table: DoorTable, so: StorageOptions, *, name: str, listed: object, hiding: Hiding, telling: Telling) -> None:
    """Hide the branch ``name``, which the table's listing describes as ``listed``, until ``hiding``'s deadline, and owe
    its announcement as deleted with the row's settled step.

    Raises:
        ServiceUnavailableError: The store did not take the reference file away; the branch still stands.
        ConcurrentModificationError: Another request owes the branch's row a restore or a purge; the branch still stands.
        OSError: The store refused the read of the reference file or the tag; the branch still stands.
    """
    entry = listed if isinstance(listed, dict) else {}
    hidden = HiddenBranch(
        table_uuid=table.resolved.require_uuid(),
        name=name,
        location=table.location,
        reference=branch_refs.read_reference(table.location, so, name),
        parent_branch=entry.get("parent_branch"),
        parent_version=int(entry["parent_version"]),
        identifier=identifier_of(entry),
        tag=hidden_branch_rows.tag_of(name),
        dropped_by=hiding.dropped_by,
        dropped_at=hiding.dropped_at,
        deadline=hiding.expires_at,
    )
    by = hidden_branch_rows.new_request()
    if not table.database.write_blocking(partial(hidden_branch_rows.owe_hide, hidden=hidden, by=by)):
        raise ConcurrentModificationError(f"another request is restoring or deleting branch {name!r} for good; delete it again once it has finished")
    dataset = table.open_unchecked(so)
    if hidden.tag not in dataset.tags.list():
        dataset.tags.create(hidden.tag, _cut_from(hidden))
    delete_table_object(table.location, so, branch_refs.reference(name))
    if branch_refs.reference_stands(table.location, so, name):
        raise ServiceUnavailableError(f"the object store did not remove the reference of branch {name!r}; delete it again")
    if not branch_refs.branch_stands(table.location, so, name):
        # Its versions went while it was being hidden (a hide that outlived its hold): nothing is kept to restore.
        _release(dataset, hidden)
        end = partial(hidden_branch_rows.end, table_uuid=hidden.table_uuid, name=name, by=by)
        _written(table.database, end, of=hidden, landed=_ended, telling=telling, news="table_branch_deleted")
        return
    settle_hide = partial(hidden_branch_rows.settle_step, table_uuid=hidden.table_uuid, name=name, step="hide", by=by)
    _written(table.database, settle_hide, of=hidden, landed=_settled, telling=telling, news="table_branch_deleted")


def _release(dataset: lance.LanceDataset, hidden: HiddenBranch) -> None:
    if hidden.tag in dataset.tags.list():
        dataset.tags.delete(hidden.tag)


def _put_back(hidden: HiddenBranch, so: StorageOptions) -> None:
    if not branch_refs.reference_stands(hidden.location, so, hidden.name):
        branch_refs.write_reference(hidden.location, so, hidden.name, text=hidden.reference)


def restore(table: DoorTable, so: StorageOptions, hidden: HiddenBranch, *, by: str, telling: Telling) -> bool:
    """Put the branch ``hidden`` records back as it was, the restore ``by`` holding its row: its reference file, then the
    tag released and the row deleted, its announcement as created owed with the delete; whether it stands again. A branch
    whose own versions are gone is not put back: its tag is released and its row ended all the same, since nothing is kept
    to restore, and nothing is announced.

    Raises:
        OSError: The store refused a step; the row stays owed, and the timer completes the restore.
    """
    stands = branch_refs.branch_stands(hidden.location, so, hidden.name)
    if stands:
        _put_back(hidden, so)
    _release(table.open_unchecked(so), hidden)
    end = partial(hidden_branch_rows.end, table_uuid=hidden.table_uuid, name=hidden.name, by=by)
    _written(table.database, end, of=hidden, landed=_ended, telling=telling, news="table_branch_created" if stands else None)
    return stands


def _open(hidden: HiddenBranch, so: StorageOptions) -> lance.LanceDataset:
    return open_dataset(hidden.location, storage_options=so.in_clear(), session=shared_lance_session())


def _history(database: Database, table_uuid: str) -> history_holds.TableHistory:
    return history_holds.TableHistory(database=database, table_uuid=table_uuid)


def _still_held(hold: history_holds.Hold) -> None:
    """Go on only while ``hold`` keeps the table's history: a step after a hold its renewals lost could delete a cut
    point's tag while a reclaim lists the refs, so it stops before claiming its row and before releasing a tag, and
    leaves its row owed; what runs between the two checks unpins no cut point.

    Raises:
        history_holds.HistoryFencedError: The hold is lost; the next pass finishes the step.
    """
    if hold.lost:
        raise history_holds.HistoryFencedError("the table's history was no longer held, so the step stopped before its next store write")


def _row_now(database: Database, hidden: HiddenBranch) -> HiddenBranch | None:
    """The row of the branch ``hidden`` names as it stands now: what a caller listed was read before its fence was held."""
    return database.read_blocking(partial(hidden_branch_rows.get, table_uuid=hidden.table_uuid, name=hidden.name))


def purge(so: StorageOptions, database: Database, *, hidden: HiddenBranch, telling: Telling, due_by: datetime | None = None) -> bool:
    """End what a recoverable delete kept of the branch ``hidden`` names; whether a hidden branch was deleted for good.
    With ``due_by``, only a row whose deadline has passed by then is purged.

    Held under the table's history fence for hidden-branch work (:mod:`lakehouse.records.history_holds`), which excludes
    every other holder on the table (another such step, a ref write, a branch create, delete or restore, and a reclaim),
    so a step the row owes is one a request cut part-way left. The row is read again inside the fence, since the one ``hidden`` gives may
    have been settled, restored or written anew since. A hide it owes is settled first (:func:`settle`, which owes its
    announcement): a branch that stands is left standing and its row ended, and only a branch the settle leaves hidden is
    purged. A restore it owes is one no request
    answered, so the purge deletes the branch whatever of it the restore put back. The purge marks the row, then deletes
    the branch with Lance's own branch delete, which removes its directory and needs the branch listed, so its reference
    file is put back first.

    Raises:
        history_holds.HistoryFencedError: Other work holds the table's history; the next pass purges it.
        OSError: The store refused a step; the row stays owed, and the next pass finishes it.
    """
    with _history(database, hidden.table_uuid).held(history_holds.HistoryWork.HIDDEN) as hold:
        return _purge_one(so, database, hold, hidden=hidden, telling=telling, due_by=due_by)


def _purge_one(
    so: StorageOptions, database: Database, hold: history_holds.Hold, *, hidden: HiddenBranch, telling: Telling, due_by: datetime | None = None
) -> bool:
    """:func:`purge`, the fence held."""
    now = _row_now(database, hidden)
    if now is None or (due_by is not None and now.deadline > due_by):
        return False
    by = hidden_branch_rows.new_request()
    if now.owed_step == "hide" and _settle_held(so, database, hold, hidden=now, by=by, telling=telling) != "kept":
        return False
    return _purge_held(so, database, hold, hidden=now, by=by)


def _purge_held(so: StorageOptions, database: Database, hold: history_holds.Hold, *, hidden: HiddenBranch, by: str) -> bool:
    _still_held(hold)
    held = database.write_blocking(partial(hidden_branch_rows.take_over_for_purge, table_uuid=hidden.table_uuid, name=hidden.name, by=by))
    if held is None:
        return False
    dataset = _open(held, so)
    if branch_refs.branch_stands(held.location, so, held.name):
        _put_back(held, so)
        if held.name in dataset.branches.list():
            dataset.branches.delete(held.name)
    else:
        _forget_reference(held, so)
    _still_held(hold)
    _release(dataset, held)
    database.write_blocking(partial(hidden_branch_rows.end, table_uuid=held.table_uuid, name=held.name, by=by))
    log.info("hidden_branch_purged", extra={"table_uuid": held.table_uuid, "branch": held.name, "dropped_at": held.dropped_at.isoformat()})
    return True


def _forget_reference(hidden: HiddenBranch, so: StorageOptions) -> None:
    """Delete the reference file of a branch whose versions are gone (a purge or a destroying delete cut after Lance
    removed them), which would otherwise list a branch that cannot be opened."""
    if branch_refs.reference_stands(hidden.location, so, hidden.name):
        delete_table_object(hidden.location, so, branch_refs.reference(hidden.name))


def settle(so: StorageOptions, database: Database, *, hidden: HiddenBranch, now: datetime, telling: Telling) -> Settled:
    """Finish or undo the step a request cut part-way left the row of the branch ``hidden`` names owing, read again
    under the table's history fence for hidden-branch work (:func:`purge`): a hide whose reference file is gone is completed and one whose file
    stands is undone, a restore is completed, and a purge is finished. A hide or restore of a branch whose own versions
    are gone ends the row and its tag, and brings back no branch. A restore whose deadline has passed at ``now`` is
    deleted for good instead, as the restore door would refuse it; one it completes brings back each hidden branch inside
    the one restored whose deadline has not passed, as the restore door does, and only once that one stands again. Each
    hide it completes, and each branch it brings back, is announced as the doors announce them. Its caller leaves a
    restore to :func:`purge` instead while an erasure of the table is in flight.

    Raises:
        history_holds.HistoryFencedError: Other work holds the table's history; the next pass settles it.
        OSError: The store refused a step; the row stays owed, and the next pass settles it.
    """
    with _history(database, hidden.table_uuid).held(history_holds.HistoryWork.HIDDEN) as hold:
        row = _row_now(database, hidden)
        if row is None:
            return "gone"
        by = hidden_branch_rows.new_request()
        match row.owed_step:
            case "purge":
                return "purged" if _purge_held(so, database, hold, hidden=row, by=by) else "gone"
            case "restore" if row.past_deadline(now):
                return "purged" if _purge_held(so, database, hold, hidden=row, by=by) else "gone"
            case "hide" | "restore":
                outcome = _settle_held(so, database, hold, hidden=row, by=by, telling=telling)
                if outcome == "restored":
                    _restore_inside(so, database, hold, outer=row, now=now, telling=telling)
                return outcome
            case None:
                return "gone"


def _restore_inside(so: StorageOptions, database: Database, hold: history_holds.Hold, *, outer: HiddenBranch, now: datetime, telling: Telling) -> None:
    """Restore each hidden branch inside ``outer``, which stands again, the fence held, each announced with its row's
    delete. A row another request owes a step is left to it, as the restore door leaves it. A step the store or the
    database refuses ends the restore there: ``outer`` and what came back before stand, and each row claimed and not
    finished owes the restore, which the next pass completes."""
    try:
        kept = database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=outer.table_uuid))
        if not (inside := branch_layout.branches_inside(outer.name, [row.name for row in kept])):
            return
        by = hidden_branch_rows.new_request()
        claimed = database.write_blocking(partial(hidden_branch_rows.claim_restore, table_uuid=outer.table_uuid, names=inside, by=by, now=now))
        for row in sorted(claimed, key=lambda row: len(row.name)):
            _settle_held(so, database, hold, hidden=row, by=by, telling=telling)
    except (OSError, ValueError, ServiceUnavailableError, InternalError, history_holds.HistoryFencedError) as exc:
        log.warning("hidden_branch_restore_stopped", extra={"table_uuid": outer.table_uuid, "branch": outer.name, "error": str(exc)[:300]})


def _settle_held(so: StorageOptions, database: Database, hold: history_holds.Hold, *, hidden: HiddenBranch, by: str, telling: Telling) -> Settled:
    """:func:`settle` of a hide or restore, the fence held: ``kept`` where the branch is hidden and its row owes nothing,
    ``restored`` where it stands again, ``undone`` where the hide never took it away, ``ended`` where its versions are
    gone, and ``gone`` where another pass settled the row first. A hide it completes, or ends with the branch's versions
    gone, owes ``table_branch_deleted``, since the door that hid it stopped before it could; a restore it completes owes
    ``table_branch_created``; an undone hide and an ended restore change nothing a reader was told."""
    step = hidden.owed_step
    if step not in ("hide", "restore"):
        raise TypeError(f"a settle of a hide or restore was handed a row owing {step!r}")
    _still_held(hold)
    held = database.write_blocking(partial(hidden_branch_rows.take_over_owed, table_uuid=hidden.table_uuid, name=hidden.name, step=step, by=by))
    if held is None:
        return "gone"
    key = {"table_uuid": held.table_uuid, "name": held.name, "by": by}
    stands = branch_refs.branch_stands(held.location, so, held.name)
    if stands and step == "hide" and not branch_refs.reference_stands(held.location, so, held.name):
        _written(database, partial(hidden_branch_rows.settle_step, step="hide", **key), of=held, landed=_settled, telling=telling, news="table_branch_deleted")
        return "kept"
    if stands and step == "restore":
        _put_back(held, so)
    if not stands:
        _forget_reference(held, so)
    _still_held(hold)
    _release(_open(held, so), held)
    news: BranchNews | None = None
    if stands and step == "restore":
        news = "table_branch_created"
    elif not stands and step == "hide":
        news = "table_branch_deleted"
    if not _written(database, partial(hidden_branch_rows.end, **key), of=held, landed=_ended, telling=telling, news=news):
        return "gone"
    if not stands:
        return "ended"
    return "restored" if step == "restore" else "undone"


def purge_all(so: StorageOptions, database: Database, *, table_uuid: str, telling: Telling) -> list[str]:
    """Delete for good every hidden branch of the table, whatever its deadline or the step its row owes, the innermost
    first, under one hold of the table's history for hidden-branch work; their names.

    For an erasure: a hidden branch's bytes may hold an erased subject, and no reader of the table's refs sees them.

    Raises:
        ConcurrentModificationError: Other work holds the table's history; ask again.
        ServiceUnavailableError: The catalog's database did not answer.
        OSError: The store refused a step; that branch's row stays owed.
    """
    try:
        with _history(database, table_uuid).held(history_holds.HistoryWork.HIDDEN) as hold:
            return _purge_every(so, database, hold, table_uuid=table_uuid, telling=telling)
    except history_holds.HistoryFencedError as exc:
        raise ConcurrentModificationError(f"the table's history is held, so its deleted branches cannot be removed now: {exc}") from exc


def _purge_every(so: StorageOptions, database: Database, hold: history_holds.Hold, *, table_uuid: str, telling: Telling) -> list[str]:
    """:func:`purge_all`, the fence held; a hold lost part-way stops it before its next store write (:func:`_still_held`).

    Raises:
        history_holds.HistoryFencedError: The hold was lost; what was not purged stays owed.
    """
    kept = database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=table_uuid))
    purged = [
        hidden.name
        for hidden in sorted(kept, key=lambda kept_one: len(kept_one.name), reverse=True)
        if _purge_one(so, database, hold, hidden=hidden, telling=telling)
    ]
    if left := database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=table_uuid)):
        raise ConcurrentModificationError(f"deleted branch {left[0].name!r} of the table is still kept once every purge ran; ask again")
    return purged


@asynccontextmanager
async def ending(so: StorageOptions, database: Database, *, table_uuid: str, telling: Telling) -> AsyncGenerator[list[str]]:
    """For a deregister: every hidden branch of the table deleted for good (:func:`purge_all`), their names handed to
    the block, then the block run, all
    under one hold of the table's history for hidden-branch work, so no branch delete hides another between the purge and
    the block's end of the table's records, whose deleted row would take the new branch's row with it and leave its tag
    and directory with nothing to end them.

    Raises:
        ConcurrentModificationError: Other work holds the table's history, or a branch's row was left; the block did not run.
        ServiceUnavailableError: The catalog's database did not answer; the block did not run.
        OSError: The store refused a purge's step; that branch's row stays owed, and the block did not run.
    """
    held = _history(database, table_uuid).held(history_holds.HistoryWork.HIDDEN)
    try:
        hold = await run_in_threadpool(held.__enter__)
    except history_holds.HistoryFencedError as exc:
        raise ConcurrentModificationError(f"the table's history is held, so its deleted branches cannot be removed now: {exc}") from exc
    try:
        try:
            purged = await run_in_threadpool(partial(_purge_every, so, database, hold, table_uuid=table_uuid, telling=telling))
            # The block ends the table's rows: a hold lost by now admits a branch delete whose row that end would take.
            _still_held(hold)
        except history_holds.HistoryFencedError as exc:
            raise ConcurrentModificationError(f"the table's history was no longer held, so it was not ended: {exc}") from exc
        yield purged
    finally:
        await run_in_threadpool(held.__exit__, None, None, None)
