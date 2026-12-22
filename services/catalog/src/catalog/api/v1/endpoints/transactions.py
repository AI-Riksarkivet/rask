"""The transaction endpoints. A transaction is named `<table id>$<transaction>`."""

from typing import cast

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    AlterTransactionRequest,
    AlterTransactionResponse,
    DescribeTransactionRequest,
    DescribeTransactionResponse,
    UnsupportedOperationError,
)

from catalog.api.dependencies import ResolverDep, TransactionTableDep
from catalog.core.identifiers import parse_identifier, reconcile_body_id, transaction_table


spec_router = APIRouter(prefix="/v1/transaction", tags=["transaction"])


@spec_router.post("/{id}/describe", response_model_exclude_none=True)
async def describe_transaction(
    *, id: str, door: TransactionTableDep, resolver: ResolverDep, body: DescribeTransactionRequest | None = None
) -> DescribeTransactionResponse:
    """The status of a table's transaction, named `<table id>$<transaction>`.

    A dropped table's transaction is `<table id>$<table uuid>`. It is `Queued` while the drop can be undone, and
    `Running` once it cannot and the table's bytes wait to be deleted; a drop that destroys the table is `Running` from
    the start. After an undrop, or once the bytes are deleted, the id names nothing.
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    if await resolver.trashed_as_transaction(segments):
        admitted = await resolver.admitted_trash("table", transaction_table(segments))
        record = next(r for r in admitted if r.uuid == segments[-1])
        final = record.past_deadline() or record.is_released
        return DescribeTransactionResponse(
            status="Running" if final else "Queued",
            properties={"operation": "drop_table", "dropped_at": record.dropped_at.isoformat(), "expires_at": record.expires_at},
        )
    answered = await run_in_threadpool(door.read_natively, "describe_transaction", DescribeTransactionRequest(id=segments))
    return cast("DescribeTransactionResponse", answered)  # typed by the method's name


@spec_router.post("/{id}/alter", response_model_exclude_none=True)
def alter_transaction(id: str, body: AlterTransactionRequest) -> AlterTransactionResponse:
    """Not supported (406): the catalog applies no alteration to a transaction.

    An id that names no table, or a body naming another id than the path, is refused with 400.
    """
    # The `dir` backend must not be asked: pylance 13.0.0 answers SUCCEEDED to an alteration and applies nothing.
    transaction_table(reconcile_body_id(parse_identifier(id), body.id))
    raise UnsupportedOperationError("AlterTransaction is not supported: the backend applies no transaction alteration")
