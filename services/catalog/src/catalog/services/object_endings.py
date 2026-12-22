"""Deletes what the catalog's database keeps for an object that has ended.

A table's contract, commit turns, history holds and commit records go with its row, through their foreign keys. A
maintenance policy has no foreign key, so it is deleted here, after the row and in the same transaction: a request that is
setting a policy holds the row until it commits, and this order makes the delete wait for it and then find the policy.
"""

from functools import partial
from typing import TYPE_CHECKING, Literal

from fastapi.concurrency import run_in_threadpool

from catalog.services import maintenance_policies as kept_policies
from catalog.services import namespace_judgements, protections
from lakehouse.events.owed_rows import owe_event
from lakehouse.records import trash
from lakehouse.records.base_registry import forget_base_record


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from catalog.core.config import CatalogStore
    from lakehouse.database import Database
    from lakehouse.events.cloud_events import CloudEvent


async def end_what_it_keeps(database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    """Delete the object's rows, in a transaction of their own.

    A caller that holds the table's history may keep holding it: the hold goes with the table's row.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    await _end_rows(database, kind, uuid=uuid)


async def end_judged_namespace(database: Database, *, uuid: str, by: str) -> bool:
    """Delete the rows of a namespace the drift repair found gone, while the repair's claim on it still holds.

    Returns:
        False where the claim of `by` was withdrawn, and nothing was deleted. The namespace may have been renamed since.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was deleted.
        CommitOutcomeUnknownError: The row's delete may have applied.
    """
    async with database.writing() as session:
        if not await namespace_judgements.end_claimed(session, uuid, by=by):
            return False
        await kept_policies.forget_policy(session, "namespace", uuid)
    return True


async def end_trashed(
    settings: CatalogStore, database: Database, record: trash.TrashRecord, *, kind: trash.TrashKind, uuid: str, announced: CloudEvent | None = None
) -> None:
    """Delete a trashed object's base record and then its rows. It may be called again after a failure.

    `announced` is owed to the bus in the transaction that deletes the rows, so the two happen together or not at all.

    A caller that deletes the object's bytes does so before this call, since the rows name the directories.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; the row stands.
        CommitOutcomeUnknownError: A delete of rows may have applied.
        StorageError: The store refused a read or a write, or did not answer it.
    """
    if record.location:
        # Before the row, which keeps the location taken. This deletes the tag a clone holds on each source table, and if
        # that fails, a clone registered at the same location would share the old tag's name.
        await run_in_threadpool(partial(forget_base_record, database, record.location, uuid=uuid, storage_options=settings.storage_options()))
    await _end_rows(database, kind, uuid=uuid, announced=announced)


async def _end_rows(database: Database, kind: Literal["table", "namespace"], *, uuid: str, announced: CloudEvent | None = None) -> None:
    async with database.writing() as session:
        ended = await _end_its_rows(session, kind=kind, uuid=uuid)
        # Of two endings of one object only the one that deletes its row tells of it.
        if ended and announced is not None:
            await owe_event(session, announced, topic="control")


def end_a_destroyed_table(database: Database, *, uuid: str) -> None:
    """Delete the rows of a table whose bytes are already gone. It blocks, so call it from a worker thread.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    database.write_blocking(partial(_end_its_rows, kind="table", uuid=uuid))


async def _end_its_rows(session: AsyncSession, *, kind: Literal["table", "namespace"], uuid: str) -> bool:
    ended = await protections.forget(session, uuid, kind=kind)
    await kept_policies.forget_policy(session, kind, uuid)
    return ended
