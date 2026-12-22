"""The endpoint that vends short-lived storage credentials for one table, for a client that reads and writes the store itself.

The router asks the permission of the requested tier before this endpoint runs, and the store then allows the credential
only what that tier may change (ADR 0170).
"""

import logging
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidTableStateError, TableBranchNotFoundError

from catalog.api.dependencies import DatabaseDep, DoorTableDep, ResolverDep, SettingsDep, VendorDep
from catalog.api.security import CurrentSubject, CurrentToken
from catalog.core.vending import (
    Tier,
    dataset_facts,
    requested_tier,
    require_vendable_bases,
    role_session_name,
    table_has_branch,
    unsanctioned_bases,
    vend_or_refuse,
)
from catalog.core.version_retention import recorded_branch
from catalog.schemas import CredentialResponse, VendedCredentials
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.records import maintenance_policies


log = logging.getLogger(__name__)


management_router = APIRouter(prefix="/management/v1/table", tags=["credentials"])


async def require_reclaimable_history(request: Request, table: DoorTableDep, resolver: ResolverDep, *, database: DatabaseDep) -> None:
    """Refuse the maintain tier for a table whose maintenance policy keeps its whole history, which the tier could delete.

    Raises:
        InvalidTableStateError: The table's policy keeps its whole history (code 19).
        ServiceUnavailableError: The policy could not be read.
    """
    if requested_tier(request.query_params) != "maintain":
        return
    namespace_uuids = await resolver.ancestor_uuids(table.resolved.segments)
    async with database.reading() as session:
        policy = await maintenance_policies.governing_policy(
            session, table_uuid=table.resolved.require_uuid(), namespace_uuids=namespace_uuids, location=table.location
        )
    if policy is not None and policy.keeps_whole_history:
        raise InvalidTableStateError("the table's maintenance policy keeps its whole history, so no credential that could delete or rewrite it is vended")


@management_router.post("/{id}/credentials", response_model_exclude_none=True, dependencies=[Depends(require_reclaimable_history)])
async def vend_credentials(
    *,
    id: str,  # noqa: ARG001
    table: DoorTableDep,
    settings: SettingsDep,
    token: CurrentToken,
    subject: CurrentSubject,
    vendor: VendorDep,
    tier: Annotated[
        Tier,
        Query(
            description="What the credential may do. `read` reads the table and needs `can_read_data`. `write` also puts data, "
            "transaction, deletion and index files and a staged manifest, which the `CreateTableVersion` operation then "
            "commits, and needs `can_write_data`. `maintain` reads every file of the table and deletes any of them, "
            "the branches' files included, but not the entries under `_refs/` that define its tags and branches. It puts "
            "nothing, and needs `can_vend_maintain`."
        ),
    ] = "read",
    branch: Annotated[
        str,
        Query(
            description="The branch the credential is for. Writes and deletes are then limited to that branch's own files under "
            "`<table>/tree/<branch>/`, and the rest of the table is read-only. Omit for main."
        ),
    ] = "",
) -> CredentialResponse:
    """Vend a short-lived storage credential for one table.

    Requires the permission of the tier asked for. With `mode` `direct`, the answer holds storage options limited to
    the table's files, the table's `location`, and the version a writer's commit follows. With `mode` `server_mediated`
    it holds no credential: read and write the table through its data endpoints. That is the answer for a table with a
    classified column, except in the `maintain` tier, for one that keeps files where no credential can be given, and in
    an estate that vends none.

    Refused with 404 when the branch does not exist; when the table does not, with 404 for the `read` tier and with 403
    for the others, as without the permission; with 409 when the table was replaced while the call ran, when it refers
    to a storage location the catalog has not approved for it, and for the `maintain` tier when its maintenance policy
    keeps the whole history (code 19); and with 503 when the store does not issue the credential.
    """
    location = table.location
    # `main` is the table itself, which no branch list names.
    branch = recorded_branch(branch) or ""
    try:
        # Checked before anything is issued: a credential for a branch that does not exist could write files that no
        # manifest refers to, under a name somebody may create later.
        if branch and not await run_in_threadpool(table_has_branch, location, settings.storage_options(), branch):
            raise TableBranchNotFoundError(f"branch {branch!r} not found on this table")
        facts = await run_in_threadpool(partial(dataset_facts, location, settings.storage_options(), branch=branch))
        # A writer can put any path in its manifest as a base, and reading through it would hand over another table's bytes,
        # so an unapproved base is refused before either answer below.
        bases = await run_in_threadpool(require_vendable_bases, location, facts, table.judge)
    except Exception:
        await run_in_threadpool(table.require_held)
        raise
    await run_in_threadpool(table.require_held)
    # The maintenance identity already reads every byte of the estate, and could reclaim nothing without a credential, so
    # neither server-mediated answer below applies to it.
    to_a_client = tier != "maintain"
    # A credential covers whole files, and Lance may write a classified column into the same file as others, so no policy can
    # leave the column out. The data endpoints do not mask it either; they only keep the files from leaving.
    if to_a_client and facts.classified:
        log.info("vend_server_mediated_classified_columns", extra={"location": location, "columns": list(facts.classified)})
        return CredentialResponse(mode="server_mediated", file_format=facts.file_format)
    # Every base here is approved, but the credential can cover only those under the table or on the operator's list.
    if to_a_client and (missed := unsanctioned_bases(location, bases.bases, settings.multibase_data_base_list)):
        log.info("vend_server_mediated_unreachable_bases", extra={"location": location, "bases": list(missed)})
        return CredentialResponse(mode="server_mediated", file_format=facts.file_format)
    # Refuses a table without a uuid before anything is issued.
    table_uuid = table.resolved.require_uuid()
    vended = await run_in_threadpool(
        partial(
            vend_or_refuse,
            vendor,
            table_location=location,
            tier=tier,
            session_name=role_session_name(subject),
            bases=bases.bases,
            data_directories=bases.data_directories,
            branch=branch,
        )
    )
    # The secret leaves the catalog in this answer only, so it is built before the audit record says it was issued.
    creds = None if vended is None else VendedCredentials(storage_options=vended.as_storage_options().in_clear(), expires_at_millis=vended.expires_at_millis)
    mode = "server_mediated" if creds is None else "direct"
    if mode == "direct":
        obj = fga_ids.table_object(table_uuid)
        audit(
            AuditAction.VEND_CREDENTIALS,
            AuditOutcome.SUCCESS,
            subject=caller_subject(token),
            resource=obj,
            tier=tier,
            door="credentials",
        )
    return CredentialResponse(mode=mode, credentials=creds, location=location, read_version=facts.read_version, file_format=facts.file_format)
