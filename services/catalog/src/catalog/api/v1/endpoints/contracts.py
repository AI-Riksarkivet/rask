"""A table's data contract: set, read and deleted at its own doors (ADR 0212).

Each door is rask's own, so it mounts at ``/management/v1`` and inherits the three rungs `api/v1/router.py` gives every
route. Addressed by name as every governed door is, and the contract is kept under the table's uuid, a row of the
catalog's database (`catalog.services.contracts`):

- ``…/contract/describe`` is a metadata read, and the router asks ``can_get_metadata``;
- ``…/contract/set`` and ``…/contract/delete`` decide what the table's commits may do to its schema, and the router
  asks ``can_set_contract``, the owner's act (`catalog.api.authz`). Each change is announced as an untargeted
  control event.

The contract is checked where every commit passes (`catalog.services.contracts`), and nowhere else: these doors hold no
version, scan no row and run no timer.
"""

from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Body
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidTableStateError
from pydantic import BaseModel, ConfigDict

from catalog.api.dependencies import ControlEmitterDep, DatabaseDep, DoorTableDep, StorageOptionsDep
from catalog.api.security import CurrentToken, actor_of
from catalog.schemas import ContractResponse
from catalog.services import contracts
from catalog.services.table_claims import DoorTable
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.records import table_rows
from lakehouse.records.table_rows import TableRow
from lakehouse.storage.options import StorageOptions


class Held(BaseModel):
    """The row holding a table's location, as a door read it on the transaction it holds; ``row`` is ``None`` when no row
    holds it."""

    model_config = ConfigDict(frozen=True)

    row: TableRow | None


management_router = APIRouter(prefix="/management/v1/table", tags=["contract"])


def _answer(table: DoorTable, record: contracts.ContractRecord | None) -> ContractResponse:
    return ContractResponse(
        table=fga_ids.canonical_object_id(table.segments),
        uuid=table.resolved.require_uuid(),
        contract=record.document if record is not None else None,
        set_by=record.set_by if record is not None else None,
        set_at=record.set_at if record is not None else None,
    )


def _require_described(table: DoorTable, so: StorageOptions, contract: contracts.Contract, *, held: Held | None = None) -> None:
    """Refuse a contract the table does not meet now, on main or on a branch: every later commit would be refused for a
    state its writer did not make. ``held`` is the caller's reading, on the transaction it holds, of the row holding the
    table's location.

    Raises:
        InvalidTableStateError: A ref's schema lacks a column the contract names, or holds it at another type or looser.
    """
    opened = table.open_unchecked if held is None else partial(table.open_within_a_transaction, now=held.row)
    main = opened(so)
    for ref, dataset in [("main", main), *((name, opened(so, branch=name)) for name in sorted(main.branches.list()))]:
        if broken := contracts.violations(contract, dataset.schema):
            raise InvalidTableStateError(
                f"the table does not meet the contract on {ref}: {'; '.join(broken)}. A contract states what the table already is; "
                "change the table first (a column made non-nullable, a key declared at create), then set the contract"
            )


def _held_and_described(table: DoorTable, so: StorageOptions, contract: contracts.Contract) -> None:
    # The row is kept under the uuid the router authorized, so the door first asks that the name still holds it.
    table.require_held()
    _require_described(table, so, contract)


@management_router.post("/{id}/contract/describe")
async def describe_table_contract(id: str, table: DoorTableDep) -> ContractResponse:
    """The data contract the table holds, as the ODCS v3 document its owner set; ``contract`` is null for a table
    holding none. Read at ``can_get_metadata``."""
    await run_in_threadpool(table.require_held)
    return _answer(table, (await table.read_governance()).contract)


@management_router.post("/{id}/contract/set")
async def set_table_contract(
    *,
    id: str,
    document: Annotated[dict[str, Any], Body()],
    table: DoorTableDep,
    database: DatabaseDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> ContractResponse:
    """Set the table's data contract: an ODCS v3 document naming the columns its consumers rely on. Asked at
    ``can_set_contract``, the table owner's.

    The document is read strictly: a quality or service-level rule is refused 406, since the catalog checks a
    contract's schema on every commit and nothing else. The table must meet the contract now, and a contract that takes
    back what the standing one promises carries a higher major version. From then on a commit that drops, renames,
    retypes or loosens a contracted column is refused 409 (code 19), through every door and from a stock client alike.

    The set is one transaction: it reads the contract the table holds, writes the new one over it while it is still the
    one read (two sets at once: the second is answered 409, code 14, to set again), and reads the table again before it
    commits, so a refusal leaves the contract exactly as it was.
    """
    contract = contracts.parsed(document)
    await run_in_threadpool(_held_and_described, table, so, contract)
    uuid = table.resolved.require_uuid()
    # Named before the transaction opens, since naming reads the store; owed in the set's transaction, so the contract
    # and its announcement commit together or not at all.
    event = await control.named(
        CatalogControlEvent(
            action="table_contract_set",
            object_type="table",
            object_id=fga_ids.table_object(uuid),
            object_name=fga_ids.canonical_object_id(table.segments),
            actor=actor_of(token),
            extra={"contract": contract.id, "version": contract.version},
        )
    )
    async with database.writing() as session:
        owed = await control.owe(session, event)
        seen = await contracts.held(session, uuid)
        record = await contracts.keep(session, uuid, contract=contract, document=document, actor=actor_of(token), seen=seen)
        # Read again with the row written and held, so a commit that landed since the first read is seen: a refusal rolls
        # the set back with nothing written. A commit judged by the contract standing before this set commits, landing after
        # this read, leaves a violation no later commit is refused for (`contracts.require_kept`), which the table shows.
        # ADR 0230 §10's exception: this read of Lance runs inside the transaction because the step's order needs it, since
        # only a refusal made before the commit leaves nothing to take back. Only a set holds its row and one pooled
        # connection for a read of Lance, and a second set waits on the row at most `contracts.keep`'s lock timeout.
        held = Held(row=await table_rows.at_path(session, table.location))
        await run_in_threadpool(partial(_require_described, table, so, contract, held=held))
    await control.send(owed)
    return _answer(table, record)


@management_router.post("/{id}/contract/delete")
async def delete_table_contract(*, id: str, table: DoorTableDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep) -> ContractResponse:
    """Delete the table's data contract (idempotent): its commits are held to no contract after. Asked at
    ``can_set_contract``."""
    await run_in_threadpool(table.require_held)
    uuid = table.resolved.require_uuid()
    deleted = await control.named(
        CatalogControlEvent(
            action="table_contract_deleted",
            object_type="table",
            object_id=fga_ids.table_object(uuid),
            object_name=fga_ids.canonical_object_id(table.segments),
            actor=actor_of(token),
        )
    )
    async with database.writing() as session:
        standing = await contracts.forget(session, uuid)
        extra = {"contract": standing.contract().id, "version": standing.contract().version} if standing is not None else None
        owed = await control.owe(session, deleted.model_copy(update={"extra": extra})) if extra is not None else None
    await control.send(owed)
    return _answer(table, None)
