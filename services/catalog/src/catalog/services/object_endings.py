"""What the catalog keeps for a governed object under its uuid (ADR 0173 §8, ADR 0230), ended with the object: its records
on the control root (`lakehouse.records.object_records`) and its rows in the catalog's database, its own row
(`rask.governed_objects`, which holds its protection), a table's data contract and maintenance policy and a namespace's
maintenance policy.

Every door that ends an object ends them here, under the uuid it read before the object went, so a kind moved from the
control root into the database changes this module and no door. What an ending missed governs nothing, since no other
object holds its uuid.
"""

from functools import partial
from typing import TYPE_CHECKING, Literal

from fastapi.concurrency import run_in_threadpool

from catalog.services import contracts, namespace_judgements, protections
from catalog.services import maintenance_policies as kept_policies
from lakehouse.records import object_records, trash
from lakehouse.records.base_registry import forget_base_record


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from catalog.core.config import CatalogStore
    from lakehouse.database import Database


async def end_what_it_keeps(settings: CatalogStore, database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    """End what the catalog keeps for the ``kind`` object ``uuid``: its records on the control root, then its rows, in a
    transaction of their own, then a table's history fence, which a caller ending the table may hold until its rows are
    gone (:func:`lakehouse.records.object_records.end_history_fence`).

    Raises:
        OSError: The store refused a delete; no row was deleted.
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    await run_in_threadpool(object_records.end_object_records, settings.registry_root, settings.storage_options(), kind, uuid=uuid)
    await _end_rows(database, kind, uuid=uuid)
    if kind == "table":
        await run_in_threadpool(partial(object_records.end_history_fence, settings.registry_root, settings.storage_options(), uuid=uuid))


async def end_judged_namespace(settings: CatalogStore, database: Database, *, uuid: str, by: str) -> bool:
    """End what the catalog keeps for the namespace ``uuid`` the drift repair's request ``by`` judged a ghost under its
    claim, only while that claim still holds its row; whether it did. Its row goes first, with its labels and its
    maintenance policy, in one transaction that deletes the row only where the claim holds it
    (``namespace_judgements.end_claimed``): a claim the catalog's timer withdrew, after which a door may have moved the
    namespace, ends nothing. Its records on the control root go after, which nothing a door does can restore once the
    row is gone; a failure there leaves them to the next request's judgement, which finds the namespace by its grants.

    Raises:
        OSError: The store refused a delete of a record; the row is gone.
        ServiceUnavailableError: The catalog's database did not answer; nothing was deleted.
        CommitOutcomeUnknownError: The row's delete may have applied.
    """
    async with database.writing() as session:
        if not await namespace_judgements.end_claimed(session, uuid, by=by):
            return False
        await _end_what_it_governs(session, "namespace", uuid=uuid)
    await run_in_threadpool(object_records.end_object_records, settings.registry_root, settings.storage_options(), "namespace", uuid=uuid)
    return True


async def end_trashed(settings: CatalogStore, database: Database, record: trash.TrashRecord, *, kind: trash.TrashKind, uuid: str) -> None:
    """End what the trashed object ``uuid`` kept for an undrop besides its grants: its data contract and maintenance
    policy, the records it holds under its uuid, a table's base record, then its own row, which holds its location and
    data directories, then a table's history fence.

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
    await run_in_threadpool(partial(_end_stored, settings, database, record, kind=kind, uuid=uuid))
    async with database.writing() as session:
        await protections.forget(session, uuid, kind=kind)
    if kind == "table":
        await run_in_threadpool(partial(object_records.end_history_fence, settings.registry_root, settings.storage_options(), uuid=uuid))


def _end_stored(settings: CatalogStore, database: Database, record: trash.TrashRecord, *, kind: trash.TrashKind, uuid: str) -> None:
    control_root, storage_options = settings.registry_root, settings.storage_options()
    object_records.end_object_records(control_root, storage_options, kind, uuid=uuid)
    if record.location:
        # Before the row: forgetting the record deletes the tag a clone holds on each source, and one the store will not
        # delete must leave the location held, or a clone registered there next would hold a tag of the same name.
        forget_base_record(database, record.location, uuid=uuid, storage_options=storage_options)


def end_a_destroyed_table(settings: CatalogStore, database: Database, *, uuid: str) -> None:
    """:func:`end_what_it_keeps` for the table ``uuid`` a destroying drop left marked with its bytes gone, on a thread of
    the caller's own: the finish of a clone's ending runs in the threadpool.

    Raises:
        OSError: The store refused a delete; no row was deleted.
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    object_records.end_object_records(settings.registry_root, settings.storage_options(), "table", uuid=uuid)
    database.write_blocking(partial(_end_its_rows, kind="table", uuid=uuid))
    object_records.end_history_fence(settings.registry_root, settings.storage_options(), uuid=uuid)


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
