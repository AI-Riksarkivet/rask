"""What the catalog keeps for a governed object under its uuid (ADR 0173 §8, ADR 0230), ended with the object: its rows
in the catalog's database, its own row (`rask.governed_objects`, which holds its protection), a table's data contract and
maintenance policy and a namespace's maintenance policy, and a table's base record. What hangs from the object's row (a
table's commit turns, history holds, commit records and committed files) goes with that row, by its foreign key's
cascade.

Every door that ends an object ends them here, under the uuid it read before the object went, so a kind that changes
where it is kept changes this module and no door. What an ending missed governs nothing, since no other object holds its
uuid.
"""

from functools import partial
from typing import TYPE_CHECKING, Literal

from fastapi.concurrency import run_in_threadpool

from catalog.services import contracts, namespace_judgements, protections
from catalog.services import maintenance_policies as kept_policies
from lakehouse.records import trash
from lakehouse.records.base_registry import forget_base_record


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from catalog.core.config import CatalogStore
    from lakehouse.database import Database


async def end_what_it_keeps(database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    """End what the catalog keeps for the ``kind`` object ``uuid``: its rows, in a transaction of their own. A table's
    commit turns and history holds go with its row, so a caller ending the table may hold its history until the row is
    gone, and no take of either is admitted after (:mod:`lakehouse.records.history_holds`,
    :mod:`catalog.services.commit_turns`).

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    await _end_rows(database, kind, uuid=uuid)


async def end_judged_namespace(database: Database, *, uuid: str, by: str) -> bool:
    """End what the catalog keeps for the namespace ``uuid`` the drift repair's request ``by`` judged a ghost under its
    claim, only while that claim still holds its row; whether it did. Its row goes, with its labels and its maintenance
    policy, in one transaction that deletes the row only where the claim holds it (``namespace_judgements.end_claimed``):
    a claim the catalog's timer withdrew, after which a door may have moved the namespace, ends nothing.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was deleted.
        CommitOutcomeUnknownError: The row's delete may have applied.
    """
    async with database.writing() as session:
        if not await namespace_judgements.end_claimed(session, uuid, by=by):
            return False
        await _end_what_it_governs(session, "namespace", uuid=uuid)
    return True


async def end_trashed(settings: CatalogStore, database: Database, record: trash.TrashRecord, *, kind: trash.TrashKind, uuid: str) -> None:
    """End what the trashed object ``uuid`` kept for an undrop besides its grants: its data contract and maintenance
    policy, a table's base record, then its own row, which holds its location and data directories, and with it what
    hangs from that row.

    The row goes last: it is all that still names what the object holds, so a failure before it is deleted leaves it for
    the next attempt to end. Every step is idempotent. The base record is forgotten before the row
    (:func:`lakehouse.records.base_registry.forget_base_record`): a caller that deletes the bytes deletes the directories
    before this.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; the row stands.
        CommitOutcomeUnknownError: A delete of rows may have applied.
        StorageError: The store refused a read or a write, or did not answer it.
    """
    async with database.writing() as session:
        await _end_what_it_governs(session, kind, uuid=uuid)
    if record.location:
        # Before the row: forgetting the record deletes the tag a clone holds on each source, and one the store will not
        # delete must leave the location held, or a clone registered there next would hold a tag of the same name.
        await run_in_threadpool(partial(forget_base_record, database, record.location, uuid=uuid, storage_options=settings.storage_options()))
    async with database.writing() as session:
        await protections.forget(session, uuid, kind=kind)


def end_a_destroyed_table(database: Database, *, uuid: str) -> None:
    """:func:`end_what_it_keeps` for the table ``uuid`` a destroying drop left marked with its bytes gone, on a thread of
    the caller's own: the finish of a clone's ending runs in the threadpool.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    database.write_blocking(partial(_end_its_rows, kind="table", uuid=uuid))


async def _end_rows(database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    async with database.writing() as session:
        await _end_its_rows(session, kind=kind, uuid=uuid)


async def _end_its_rows(session: AsyncSession, *, kind: Literal["table", "namespace"], uuid: str) -> None:
    await protections.forget(session, uuid, kind=kind)
    await _end_what_it_governs(session, kind, uuid=uuid)


async def _end_what_it_governs(session: AsyncSession, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    await kept_policies.forget_policy(session, kind, uuid)
    if kind == "table":
        await contracts.forget(session, uuid)
