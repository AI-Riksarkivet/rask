"""The endpoints that set, read and delete a table's data contract (ADR 0212).

They only keep the contract, under the table's uuid. `catalog.services.contracts` holds each commit to it.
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
    """The row holding a table's location, read inside the caller's transaction; `None` when no row holds it."""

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
    """Refuse a contract the table does not meet now, on main or on a branch.

    Every later commit would otherwise be refused for a state its writer did not make.

    Args:
        table: The table the contract is for.
        so: The options its store is read with.
        contract: The contract judged.
        held: The row of the table's location, for a caller that holds a transaction open.

    Raises:
        InvalidTableStateError: A schema lacks a column the contract names, or holds it at another type or looser.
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
    # The caller was authorized on the table's uuid, so the name must still hold that table.
    table.require_held()
    _require_described(table, so, contract)


@management_router.post("/{id}/contract/describe")
async def describe_table_contract(id: str, table: DoorTableDep) -> ContractResponse:  # noqa: ARG001
    """The table's data contract, an ODCS v3 document; `contract` is null when it has none.

    Requires `can_get_metadata`.
    """
    await run_in_threadpool(table.require_held)
    return _answer(table, (await table.read_governance()).contract)


@management_router.post("/{id}/contract/set")
async def set_table_contract(
    *,
    id: str,  # noqa: ARG001
    document: Annotated[dict[str, Any], Body()],
    table: DoorTableDep,
    database: DatabaseDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> ContractResponse:
    """Set the table's data contract: an ODCS v3 document naming the columns its consumers rely on.

    Requires `can_set_contract`, which the table's owner and modifiers hold. From then on, any commit that drops, renames,
    retypes or loosens a contracted column is refused with 409 (code 19).

    A quality or service-level rule is refused with 406, because the catalog checks only the schema. The table must
    meet the contract now, on every branch, or it is refused with 409 (code 19). A changed contract must carry a higher
    version than the current one, and a higher major version when it takes back what the current one promises, or it is
    refused with 400. Of two sets at once the second is refused with 409 (code 14) and can be sent again. A refusal
    leaves the current contract as it was. Setting the contract the table already has changes nothing and is not
    announced.
    """
    contract = contracts.parsed(document)
    await run_in_threadpool(_held_and_described, table, so, contract)
    uuid = table.resolved.require_uuid()
    # Named before the transaction opens, since naming reads the store. It is owed inside, so that the contract and its
    # announcement commit together.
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
        seen = await contracts.held(session, uuid)
        if seen is not None and seen.document == document:
            return _answer(table, seen)
        owed = await control.owe(session, event)
        record = await contracts.keep(session, uuid, contract=contract, document=document, actor=actor_of(token), seen=seen)
        # The table is read again with the row held, so a commit that landed since the first read is seen and a refusal
        # rolls the set back. This is the exception to ADR 0230 §10's rule that no transaction waits on the store: it holds
        # one connection for the read, and a second set waits at most the lock timeout of `contracts.keep`. A commit judged
        # by the old contract can still land after this read; no later commit is refused for the violation it leaves.
        held = Held(row=await table_rows.at_path(session, table.location))
        await run_in_threadpool(partial(_require_described, table, so, contract, held=held))
    await control.send(owed)
    return _answer(table, record)


@management_router.post("/{id}/contract/delete")
async def delete_table_contract(*, id: str, table: DoorTableDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep) -> ContractResponse:  # noqa: ARG001
    """Delete the table's data contract, so that its commits are held to none.

    Requires `can_set_contract`. A table without a contract is answered the same way.
    """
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
