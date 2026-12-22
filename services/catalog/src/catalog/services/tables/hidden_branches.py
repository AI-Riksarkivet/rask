"""Hide a deleted branch, put it back, or delete it for good.

A recoverable delete tags the version the branch was cut from and removes the branch's reference file. Lance then no
longer lists the branch, and lists it again when the file is back (pylance 14.0.3). Its data stays.

Each step is written on the branch's row before the store is touched. If a request stops half-way, the row still owes the
step, and `settle` completes or undoes it later. The event that tells of a branch's end or return is owed in the
transaction that makes it true, so it is neither lost nor sent for a change that did not happen.

The synchronous functions here block, and must run on a worker thread of the app's loop, which they publish events on.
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
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, TransactionRolledBackError
from lakehouse.records import history_holds
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession


log = logging.getLogger(__name__)


#: The event a step sends: the branch is gone, or it is back.
type BranchNews = Literal["table_branch_deleted", "table_branch_created"]


class Telling(BaseModel):
    """How the steps on a table's hidden branches announce what they changed. Made by `telling`."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    control: CatalogControl
    #: The authenticated caller as its OpenFGA user, or `None` when the catalog acts on its own.
    actor: str | None
    table_name: str | None
    namespace_uuid: str | None

    def event(self, branch: HiddenBranch, news: BranchNews) -> CatalogControlEvent:
        """The event that announces `news` of `branch`."""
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
    """Look up the table's namespace once, on the event loop, for the steps that follow.

    The lookup may use the thread pool. A step that made it from its own worker thread would hold one thread while it
    waited for another, and would wait for ever when the pool is full.
    """
    named = await control.named(
        CatalogControlEvent(action="table_branch_deleted", object_type="table", object_id=fga_ids.table_object(table_uuid), object_name=table_name, actor=actor)
    )
    return Telling(control=control, actor=actor, table_name=table_name, namespace_uuid=named.namespace_uuid)


class Hiding(BaseModel):
    """What one recoverable delete records on every branch it hides."""

    model_config = ConfigDict(frozen=True)

    dropped_by: str
    dropped_at: datetime
    expires_at: datetime
    telling: Telling


#: What `settle` did. `kept`: the branch is hidden. `restored`: it is back. `undone`: a hide was undone, so it was never
#: gone. `ended`: its versions are gone and so is its row. `purged`: it was deleted for good. `gone`: nothing was owed.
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
    """Write to a branch's row and owe the event in the same transaction, then publish the event.

    When the database does not say whether the transaction landed, the row is read again and `landed` decides.

    Returns:
        What `write` answered: whether it found the row to change.

    Raises:
        CommitOutcomeUnknownError: The transaction may have landed, and the row does not show that it did. The step stays
            owed.
        ServiceUnavailableError: The catalog's database did not answer, or the event could not be signed. Nothing was
            written.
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
    """The version the branch was cut from, in the form pylance takes."""
    return hidden.parent_version if hidden.parent_branch is None else (hidden.parent_branch, hidden.parent_version)


def hide(table: DoorTable, so: StorageOptions, *, name: str, listed: object, hiding: Hiding, telling: Telling) -> None:
    """Hide the branch `name` until the deadline in `hiding`. `listed` is its entry in the table's branch listing.

    After any of these errors the branch still exists, and the delete can be repeated.

    Raises:
        ServiceUnavailableError: The store did not remove the reference file.
        ConcurrentModificationError: Another request is restoring the branch or deleting it for good.
        OSError: The store refused to read the reference file or to write the tag.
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
        # Its versions were deleted meanwhile, which can happen when this took longer than its hold. Nothing can be restored.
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
    """Put a hidden branch back. The caller must have claimed its row for the restore under the token `by`.

    `False` when the branch's versions are gone. Its tag and its row are removed all the same, and nothing is announced.

    Raises:
        OSError: The store refused a step. The row still owes the restore, and the catalog completes it later.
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
    """Stop when the hold on the table's history was lost. Call it before claiming a row and before releasing a tag.

    Without the hold, a reclaim could be listing the refs while the tag goes, and delete the version it kept.

    Raises:
        history_holds.HistoryFencedError: The hold was lost. The row still owes its step.
    """
    if hold.lost:
        raise history_holds.HistoryFencedError("the table's history was no longer held, so the step stopped before its next store write")


def _row_now(database: Database, hidden: HiddenBranch) -> HiddenBranch | None:
    """The branch's row, read again. The caller read `hidden` before it held the table's history."""
    return database.read_blocking(partial(hidden_branch_rows.get, table_uuid=hidden.table_uuid, name=hidden.name))


def purge(so: StorageOptions, database: Database, *, hidden: HiddenBranch, telling: Telling, due_by: datetime | None = None) -> bool:
    """Delete a hidden branch for good. It holds the table's history alone, so no request is at work on the branch.

    A row that still owes a hide is settled first: when the branch was never gone it is kept. A row that owes a restore is
    purged, because no caller was told that the branch is back.

    Args:
        so: The options that reach the store.
        database: The catalog's database.
        hidden: The branch to delete. Its row is read again here.
        telling: How a settled hide is announced.
        due_by: Leave the branch alone when its deadline is after this.

    Returns:
        Whether a hidden branch was deleted.

    Raises:
        history_holds.HistoryFencedError: Other work holds the table's history.
        OSError: The store refused a step. The row still owes the purge.
    """
    with _history(database, hidden.table_uuid).held(history_holds.HistoryWork.HIDDEN) as hold:
        return _purge_one(so, database, hold, hidden=hidden, telling=telling, due_by=due_by)


def _purge_one(
    so: StorageOptions, database: Database, hold: history_holds.Hold, *, hidden: HiddenBranch, telling: Telling, due_by: datetime | None = None
) -> bool:
    """`purge`, with the table's history held."""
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
        _put_back(held, so)  # Lance deletes only a branch it lists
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
    """Delete the reference file of a branch whose versions are gone. Lance would list a branch nobody can open."""
    if branch_refs.reference_stands(hidden.location, so, hidden.name):
        delete_table_object(hidden.location, so, branch_refs.reference(hidden.name))


def settle(so: StorageOptions, database: Database, *, hidden: HiddenBranch, now: datetime, telling: Telling) -> Settled:
    """Finish or undo the step that a stopped request left on a hidden branch's row.

    A hide is completed when the reference file is gone and undone when it is there. A purge is completed. A restore is
    completed, with the hidden branches inside the restored one, unless its deadline has passed at `now`: then the branch
    is deleted for good. When the branch's versions are gone, its tag and row are removed.

    While an erasure of the table is under way, call `purge` for a row that owes a restore. This would bring the branch
    back.

    Raises:
        history_holds.HistoryFencedError: Other work holds the table's history.
        OSError: The store refused a step. The row still owes it.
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
    """Restore the hidden branches inside `outer`, which is back. Rows that owe another step are left alone.

    A failure is logged and does not raise. What is back stays, and each claimed row that was not finished still owes the
    restore.
    """
    try:
        kept = database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=outer.table_uuid))
        if not (inside := branch_layout.branches_inside(outer.name, [row.name for row in kept])):
            return
        by = hidden_branch_rows.new_request()
        claimed = database.write_blocking(partial(hidden_branch_rows.claim_restore, table_uuid=outer.table_uuid, names=inside, by=by, now=now))
        for row in sorted(claimed, key=lambda row: len(row.name)):
            _settle_held(so, database, hold, hidden=row, by=by, telling=telling)
    except (OSError, ValueError, ServiceUnavailableError, InternalError, TransactionRolledBackError, history_holds.HistoryFencedError) as exc:
        log.warning("hidden_branch_restore_stopped", extra={"table_uuid": outer.table_uuid, "branch": outer.name, "error": str(exc)[:300]})


def _settle_held(so: StorageOptions, database: Database, hold: history_holds.Hold, *, hidden: HiddenBranch, by: str, telling: Telling) -> Settled:
    """`settle` for a hide or a restore, with the table's history held.

    An undone hide and a restore of a branch without versions announce nothing, since readers saw no change.
    """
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
    """Delete every hidden branch of the table for good, whatever its deadline, and return their names.

    An erasure needs this: a hidden branch may hold the erased subject's data, and the table's refs do not show it.

    Raises:
        ConcurrentModificationError: Other work holds the table's history, or a hidden branch is left.
        ServiceUnavailableError: The catalog's database did not answer.
        OSError: The store refused a step. That branch's row still owes the purge.
    """
    try:
        with _history(database, table_uuid).held(history_holds.HistoryWork.HIDDEN) as hold:
            return _purge_every(so, database, hold, table_uuid=table_uuid, telling=telling)
    except history_holds.HistoryFencedError as exc:
        raise ConcurrentModificationError(f"the table's history is held, so its deleted branches cannot be removed now: {exc}") from exc


def _purge_every(so: StorageOptions, database: Database, hold: history_holds.Hold, *, table_uuid: str, telling: Telling) -> list[str]:
    """`purge_all`, with the table's history held. Inner branches go first.

    Raises:
        history_holds.HistoryFencedError: The hold was lost half-way.
        ConcurrentModificationError: A hidden branch is left.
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
    """Delete the table's hidden branches for good, then run the block that ends the table's row, under one hold.

    The block gets the names of the deleted branches. Without the hold, a branch hidden in between would lose its row with
    the table's, and nothing would ever remove its tag and its directory.

    When it raises one of the errors below, the block did not run.

    Raises:
        ConcurrentModificationError: Other work holds the table's history, or a hidden branch is left.
        ServiceUnavailableError: The catalog's database did not answer.
        OSError: The store refused a step. That branch's row still owes the purge.
    """
    held = _history(database, table_uuid).held(history_holds.HistoryWork.HIDDEN)
    try:
        hold = await run_in_threadpool(held.__enter__)
    except history_holds.HistoryFencedError as exc:
        raise ConcurrentModificationError(f"the table's history is held, so its deleted branches cannot be removed now: {exc}") from exc
    try:
        try:
            purged = await run_in_threadpool(partial(_purge_every, so, database, hold, table_uuid=table_uuid, telling=telling))
            _still_held(hold)
        except history_holds.HistoryFencedError as exc:
            raise ConcurrentModificationError(f"the table's history was no longer held, so it was not ended: {exc}") from exc
        yield purged
    finally:
        await run_in_threadpool(held.__exit__, None, None, None)
