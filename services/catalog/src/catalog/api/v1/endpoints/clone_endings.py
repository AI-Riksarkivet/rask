"""The endpoints maintenance finishes the ending of a registered clone through.

A request that ends a clone records its ending first and removes the record last, so a record still standing is an
ending that stopped part-way. The router-wide authorization passes these paths, so the gate is this router's own
dependency.
"""

from functools import partial
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Path
from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError

from catalog.api.dependencies import DatabaseDep, SettingsDep
from catalog.api.security import CurrentToken
from catalog.api.v1.endpoints.trash_reclaim import require_can_reclaim_trash
from catalog.services import clone_endings
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.maintenance_doors import CloneEndingEntry, CloneEndingFinishResponse, CloneEndingsResponse


management_router = APIRouter(prefix="/management/v1/clone-endings", tags=["trash-reclaim"], dependencies=[Depends(require_can_reclaim_trash)])

#: The SHA-256 of the clone's location.
DigestPath = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
#: The token of the request that recorded the ending, which names one ending under the digest.
FilingPath = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]


@management_router.get("")
async def list_clone_endings(database: DatabaseDep) -> CloneEndingsResponse:
    """List the endings of registered clones that were never completed, oldest first.

    Requires `can_reclaim_trash`. Complete each with its `finish` operation.
    """
    endings = await clone_endings.listing(database)
    return CloneEndingsResponse(
        endings=[CloneEndingEntry(digest=ending.digest, filing=ending.filing, door=ending.door, filed_at=ending.filed_at) for ending in endings]
    )


@management_router.post("/{digest}/{filing}/finish")
async def finish_clone_ending(
    *, digest: DigestPath, filing: FilingPath, settings: SettingsDep, database: DatabaseDep, token: CurrentToken
) -> CloneEndingFinishResponse:
    """Release what an ended clone still holds, chiefly its tags on its source tables, then remove its ending.

    Requires `can_reclaim_trash`. Refused with 409 (code 19) while the request that ended the clone, or another finish,
    may still be acting on it, and while another table or the clone itself stands at the location. A clone still standing
    a day after its ending was recorded is kept: the ending is removed, nothing is released, and the answer says `kept`.
    Refused with 409 (code 14) when another finish took the ending over first, and with 404 when there is no such ending.
    After a 503 the ending stands and can be finished again.
    """
    subject = caller_subject(token)
    try:
        outcome = await run_in_threadpool(partial(clone_endings.finish, settings, database, digest=digest, filing=filing, token=uuid4().hex))
    except LanceNamespaceError as refused:
        audit(AuditAction.CLONE_ENDING_FINISH, AuditOutcome.FAILURE, subject=subject, resource=f"clone_ending:{digest}/{filing}", reason=str(refused)[:300])
        raise
    audit(
        AuditAction.CLONE_ENDING_FINISH,
        AuditOutcome.SUCCESS,
        subject=subject,
        **about_table(outcome.table, outcome.uuid),
        ending=f"{digest}/{filing}",
        sources_released=",".join(outcome.released),
        kept=outcome.kept,
    )
    return CloneEndingFinishResponse(tags_released=len(outcome.released), kept=outcome.kept)
