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

from catalog.services import contracts, protections
from catalog.services import maintenance_policies as kept_policies
from lakehouse.records import object_records, trash


if TYPE_CHECKING:
    from catalog.core.config import CatalogStore
    from lakehouse.database import Database


async def end_what_it_keeps(settings: CatalogStore, database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    """End what the catalog keeps for the ``kind`` object ``uuid``: its records on the control root, then its rows, in a
    transaction of their own.

    Raises:
        OSError: The store refused a delete; no row was deleted.
        ServiceUnavailableError: The catalog's database did not answer; no row was deleted.
        CommitOutcomeUnknownError: The rows' delete may have applied.
    """
    await run_in_threadpool(object_records.end_object_records, settings.registry_root, settings.storage_options(), kind, uuid=uuid)
    await _end_rows(database, kind, uuid=uuid)


async def end_trashed(settings: CatalogStore, database: Database, record: trash.TrashRecord, *, kind: trash.TrashKind, uuid: str) -> None:
    """End what the trashed object ``uuid`` kept for an undrop besides its grants: its rows, then what
    `lakehouse.records.trash.end` ends (its records, a table's base record and claim), ``record`` last, so a failure before
    it leaves the record for the next attempt.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was ended.
        CommitOutcomeUnknownError: The rows' delete may have applied.
        UnreadableBaseRecordError: The table's base record exists and cannot be read.
        StorageError: The store refused a read or a write, or did not answer it.
    """
    await _end_rows(database, kind, uuid=uuid)
    await run_in_threadpool(partial(trash.end, settings.registry_root, settings.storage_options(), record, kind=kind, uuid=uuid))


async def _end_rows(database: Database, kind: Literal["table", "namespace"], *, uuid: str) -> None:
    async with database.writing() as session:
        await protections.forget(session, uuid)
        await kept_policies.forget_policy(session, kind, uuid)
        if kind == "table":
            await contracts.forget(session, uuid)
