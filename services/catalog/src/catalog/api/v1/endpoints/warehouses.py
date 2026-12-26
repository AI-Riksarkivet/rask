"""The endpoints that create, list, suspend, protect, check and delete warehouses.

A warehouse is one bucket of one project, and its id is the first part of the name of everything in it.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from functools import partial
from typing import Annotated, Any, Final

from anyio import from_thread
from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DropNamespaceRequest,
    InternalError,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceAlreadyExistsError,
    NamespaceNotEmptyError,
    NamespaceNotFoundError,
    PermissionDeniedError,
    ServiceUnavailableError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api import idempotency as idem
from catalog.api.announcing import Announcer, AnnouncerDep, Filing
from catalog.api.authz import decisions, door_gates, hierarchy, object_grants, objects, visible_pages, warehouse_grants
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.declared import DECLARES_WAREHOUSES, Author, admit_change, admit_read, author_of, refuse_what_git_declares
from catalog.api.dependencies import (
    ControlEmitterDep,
    DatabaseDep,
    ObjectUuids,
    ObjectUuidsDep,
    VendorDep,
    namespace_for_root,
)
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.api.security import Caller, CurrentToken, actor_of, record_actor_of
from catalog.core import native
from catalog.core.config import CatalogStorageSettings, Settings
from catalog.core.identifiers import parse_identifier
from catalog.core.lineage_emit import DEREGISTER_TABLE
from catalog.core.not_found import WarehouseNotFoundError
from catalog.core.store_endpoint import names_the_estate_store, require_estate_store
from catalog.core.vending import CredentialVendor, role_session_name
from catalog.schemas import (
    CreateWarehouseRequest,
    DeleteProfile,
    DeleteWarehouseResponse,
    ProtectionResponse,
    SetProtectionRequest,
    TrashListing,
    WarehouseListing,
    WarehouseResponse,
)
from catalog.services import (
    declaration,
    delete_runs,
    granted_creates,
    namespace_subtrees,
    protections,
    request_lease,
    storage_probe,
    table_rows,
    trash_doors,
    warehouse_removal,
    warehouses,
)
from catalog.services import projects as project_registry
from catalog.services.announcement_intents import Announcement, ControlMessage, Unregistered, WarehouseEnded, unidentified_table_deregistered
from catalog.services.events_owed import OwedEvent
from catalog.services.governed_object import GovernedObject
from catalog.services.owed_control import CatalogControl, owe_control
from catalog.services.registries import GIT, Claim, ListingKey, ProtectionChange, judge_claim
from catalog.services.row_holds import AttemptTakenOverError, DeleteRun
from catalog.services.row_locks import waiting_at_most
from catalog.services.vend_probe import (
    CAS_CHECK,
    CAS_RESERVE,
    ENCRYPTED_WRITE,
    FINAL_MANIFEST_CHECK,
    REF_CHECK,
    SCOPE_CHECK,
    ProbeReport,
    summarize_probe,
)
from catalog.services.warehouses import BucketClaim, Provisioned, WantedWarehouse
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.door_caller import caller_subject
from lakehouse.naming import ANONYMOUS, CATALOG_DELIMITER, CONTROL_ID_RE
from lakehouse.problems.ns_errors import PartiallyAppliedError, status_for
from lakehouse.records import trash, warehouse_records
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashRecord
from lakehouse.records.warehouse_records import WarehouseRecord, WarehouseStatus
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.uri import split_s3_uri


log = logging.getLogger(__name__)

#: The checks whose failure means the store does not keep a guarantee the catalog needs. Any other failure means the
#: store could not be asked.
_CONFORMANCE_CHECKS: Final = frozenset({SCOPE_CHECK, CAS_RESERVE, CAS_CHECK, ENCRYPTED_WRITE, FINAL_MANIFEST_CHECK, REF_CHECK})

management_router = APIRouter(prefix="/management/v1/warehouses", tags=["warehouse"])

#: What the page tokens of the two listings here are sealed for.
_LISTING: Final = "warehouses"
_TRASH_LISTING: Final = "warehouse-trash"

_ID_RE = CONTROL_ID_RE
#: Held on the estate by who may give a project a bucket that already stands and carries no warehouse's mark.
_ADOPTS_BUCKET: Final = "can_adopt_bucket"


def _validate_id(value: str, *, what: str) -> str:
    if not _ID_RE.match(value):
        raise InvalidInputError(f"invalid {what} {value!r}: must match {_ID_RE.pattern}")
    return value


@management_router.post("", response_model_exclude_none=True)
async def create_warehouse(
    *,
    request: Request,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
    vendor: VendorDep,
    body: CreateWarehouseRequest,
) -> WarehouseResponse:
    """Create a warehouse and its bucket.

    Requires `can_create_warehouse` on the project, and `can_administer` too when `protected` is sent; the caller becomes
    the warehouse's owner. The bucket is created, named after the warehouse unless `bucket` says otherwise, and its store
    is tested first. Sending the request again is safe: a warehouse that stands is changed only in the fields that are
    sent, and one that was deleted with its data kept is brought back.

    A bucket that already exists is taken only when it was made for this warehouse. `adopt_bucket` takes another that
    belongs to no warehouse, and requires `can_adopt_bucket` on the estate.

    `managed_by: git` creates a warehouse that is managed by a declaration. It requires `can_declare_warehouses` on the
    estate instead, and grants the caller nothing. A warehouse that is not managed that way is taken over only with `adopt`.

    Refused with 400 when an id is malformed or reserved, when `endpoint` names another object store, or when the store
    fails its test, which `POST /management/v1/warehouses/{warehouse_id}/validate` describes. It is refused with 403 when
    the warehouse is managed by a declaration and the request is not, 404 when the project does not exist, 406 when the
    warehouse stands in another object store and the request sends no `endpoint`, and 409 when the id or the bucket belongs
    to another warehouse, the warehouse has another bucket, or the bucket or the warehouse stands and may be taken over only
    as described above. 409 with code 14 means that the warehouse is being created or deleted by another request, and 503
    that the store could not be tested: send the request again.
    """
    wanted = wanted_warehouse(context.settings, body)
    await hierarchy.require_project_exists(database, wanted.project)
    if wanted.claim is not None:
        await door_gates.require_relation(context, relation=DECLARES_WAREHOUSES, obj=context.settings.fga_root_object)
    else:
        await door_gates.require_can_create_warehouse(context, project=wanted.project)
        if body.protected is not None:
            await _require_project_admin(context, project=wanted.project)
    # Taking over a bucket gives its data to this project, so a project's own administrator may not decide it.
    if body.adopt_bucket:
        await door_gates.require_relation(context, relation=_ADOPTS_BUCKET, obj=context.settings.fga_root_object)
    record = await establish_warehouse(
        request, context, body, wanted=wanted, database=database, control=control, vendor=vendor, author=author_of(context.token)
    )
    return WarehouseResponse.of(record, estate=context.settings.trash_grace_days)


def wanted_warehouse(settings: Settings, body: CreateWarehouseRequest) -> WantedWarehouse:
    """The warehouse a create asks for. A field the request leaves out is `None`, and its protection is not carried over.

    Raises:
        InvalidInputError: An id is malformed or the estate's own, or the endpoint is not the estate's object store. The
            catalog would sign with its own key toward a host the caller chose.
    """
    warehouse_id = _validate_id(body.id, what="warehouse id")
    project = _validate_id(body.project, what="project id")
    bucket = _validate_id(body.bucket or body.id, what="bucket name")
    if warehouse_id == settings.estate_warehouse:
        raise InvalidInputError(f"warehouse id {warehouse_id!r} is the estate's own warehouse; choose another")
    if not names_the_estate_store(body.endpoint, estate=settings.s3_endpoint):
        raise InvalidInputError(
            f"endpoint {body.endpoint!r} is not the estate's object store. A warehouse in another store needs a credential "
            "reference the catalog consumes on every open, provision and vend, and none is consumed yet, so the catalog "
            "would sign with the estate's own key toward that host. Omit `endpoint` to use the estate's store."
        )
    profile = body.delete_profile
    claim = None if body.managed_by is None else Claim.ADOPT if body.adopt else Claim.DECLARE
    return WantedWarehouse(
        id=warehouse_id,
        project=project,
        bucket=bucket,
        endpoint=body.endpoint,
        delete_mode=profile.mode if profile is not None else None,
        trash_grace_days=profile.grace_days if profile is not None else None,
        claim=claim,
    )


async def establish_warehouse(
    request: Request,
    context: AuthzContext,
    body: CreateWarehouseRequest,
    *,
    wanted: WantedWarehouse,
    database: Database,
    control: CatalogControl,
    vendor: CredentialVendor,
    author: Author | None,
) -> WarehouseRecord:
    """Create a warehouse, or change the standing one to match, for a caller already authorized.

    The create first holds the warehouse's row, so that no other create or delete of it touches the store meanwhile. Then
    the bucket is made and tested, and the row and the grants are written in one transaction. A failure ends the hold and
    removes a bucket made here when its store failed the test. A create that is killed leaves the hold until its lease
    passes, when the next create or the catalog's timer ends it.

    Raises:
        NamespaceAlreadyExistsError: The id or the bucket is another warehouse's, the warehouse has another bucket, or the
            bucket stands without this warehouse's mark and is not adopted.
        ProjectNotFoundError: The project is gone, or it is being deleted.
        PermissionDeniedError: Git declares the warehouse and the create does not claim it.
        NotDeclaredByGitError: The create claims a warehouse git does not declare, without adopting it.
        InvalidInputError: The bucket is reserved, or its store failed the test.
        UnsupportedOperationError: The standing warehouse names another store, and the create names none.
        ServiceUnavailableError: The store could not be tested.
        ConcurrentModificationError: Another request is creating or deleting the warehouse, or took this one's hold over.
    """
    attempt = warehouses.new_claim_attempt()
    try:
        # Inside the `try`, since a commit whose answer was lost may still have made the hold.
        taken = await _refuse_a_taken_id_or_bucket(database, wanted, settings=context.settings, owner=context.token, attempt=attempt)
        replaced, record, owed = await _establish(
            request, context, body, wanted=wanted, taken=taken, database=database, control=control, vendor=vendor, author=author
        )
    except Exception:
        await _withdraw(database, wanted.id, attempt)
        raise
    _log_established(replaced, record)
    await control.send(*owed)
    return record


async def _establish(
    request: Request,
    context: AuthzContext,
    body: CreateWarehouseRequest,
    *,
    wanted: WantedWarehouse,
    taken: _Taken,
    database: Database,
    control: CatalogControl,
    vendor: CredentialVendor,
    author: Author | None,
) -> tuple[WarehouseRecord | None, WarehouseRecord, list[OwedEvent | None]]:
    """Make and test the bucket, and write the warehouse. Answers the warehouse replaced, the one written and the events owed."""
    warehouse_id, project, bucket = wanted.id, wanted.project, wanted.bucket
    # A warehouse that has this bucket in its row may mark it whatever it carries. A new one must find its own mark on it,
    # make it, or adopt it unmarked.
    held = taken.held
    claim = BucketClaim.HELD if not held.is_claim else BucketClaim.ADOPT if body.adopt_bucket else BucketClaim.MARKED
    provision = partial(warehouses.provision_bucket, bucket, context.settings.storage_options(), warehouse_id=warehouse_id, claim=claim)
    provisioned = await run_in_threadpool(provision)
    try:
        await _require_a_conforming_store(context.settings, vendor, f"s3://{bucket}", warehouse_id=warehouse_id, author=author)
    except Exception:
        await _give_back(database, context.settings, held, provisioned=provisioned)
        raise
    actor = author.actor if author is not None else None
    if body.protected is not None:
        wanted = wanted.model_copy(update={"protection": ProtectionChange(protected=body.protected, by=actor or ANONYMOUS)})

    async def owe(session: AsyncSession, replaced: WarehouseRecord | None, record: WarehouseRecord) -> list[OwedEvent | None]:
        owed: list[OwedEvent | None] = []
        changed = _changed_settings(replaced, record) if replaced is not None else {}
        if replaced is None or changed:
            event = await owe_control(
                control,
                session,
                action="warehouse_updated" if changed else "warehouse_created",
                object_type="warehouse",
                object_id=fga_ids.warehouse_object(warehouse_id),
                actor=actor,
                extra={"bucket": bucket, "project": project, **changed},
            )
            owed.append(event)
        if _protection_changed(replaced, record):
            owed.append(await _owe_protection(control, session, warehouse_id=warehouse_id, actor=actor, protected=record.protected))
        return owed

    return await _write(request, context, wanted, database=database, author=author, judged=held, owe=owe)


def _settings(record: WarehouseRecord) -> dict[str, Any]:
    """The settings a create may change on a warehouse that stands, as the API names them. Protection has events of its own."""
    own = DeleteProfile.own(record)
    return {
        "delete_profile": None if own is None else own.model_dump(mode="json"),
        "endpoint": record.endpoint,
        "managed_by": record.managed_by or "self",
    }


def _changed_settings(replaced: WarehouseRecord, record: WarehouseRecord) -> dict[str, dict[str, Any]]:
    """The settings a create changed, as they were (`before`) and as they are (`after`). Empty where it changed none.

    None of them is a secret: an endpoint that carries a credential is refused before the row is written.
    """
    before, after = _settings(replaced), _settings(record)
    changed = [name for name in before if before[name] != after[name]]
    if not changed:
        return {}
    return {"before": {name: before[name] for name in changed}, "after": {name: after[name] for name in changed}}


def _protection_changed(replaced: WarehouseRecord | None, record: WarehouseRecord) -> bool:
    """Whether a create changed the warehouse's protection. A new warehouse starts without it."""
    return (replaced is not None and replaced.protected) != record.protected


def _log_established(replaced: WarehouseRecord | None, record: WarehouseRecord) -> None:
    """Log what a create did, by the rule its events follow: nothing for one that changed nothing."""
    named = {"warehouse": record.id, "bucket": record.bucket, "project": record.project}
    if replaced is None:
        log.info("warehouse_created", extra=named)
    elif changed := _changed_settings(replaced, record):
        log.info("warehouse_updated", extra=named | {"settings": sorted(changed["after"])})
    if _protection_changed(replaced, record):
        log.info("warehouse_protection_set", extra={"warehouse": record.id, "protected": record.protected})


async def _give_back(database: Database, settings: Settings, held: WarehouseRecord, *, provisioned: Provisioned) -> None:
    """Remove a bucket this create made, or take the mark off one it adopted, after its store failed the test.

    A failure here is logged. Nothing is done once another create took the row over, since it may have registered the
    bucket.
    """
    if provisioned is Provisioned.FOUND:
        return
    undo = warehouses.remove_made_bucket if provisioned is Provisioned.MADE else partial(warehouses.unmark_bucket, warehouse_id=held.id)
    try:
        async with database.reading() as session:
            row = await warehouses.warehouse_row(session, held.id)
        if row is None or row.holding_attempt != held.holding_attempt:
            return
        await run_in_threadpool(undo, held.bucket, settings.storage_options())
    except Exception as exc:  # noqa: BLE001 — the probe's refusal is what the caller is told
        extra = {"warehouse": held.id, "bucket": held.bucket, "provisioned": provisioned.value, "error": str(exc)[:300]}
        log.warning("warehouse_bucket_not_given_back", extra=extra)


async def _withdraw(database: Database, warehouse_id: str, attempt: str) -> None:
    """End a failed create's hold on the warehouse's row. A failure here is logged, and the hold ends with its lease."""
    try:
        async with database.filing() as session:
            withdrawn = await warehouses.withdraw_hold(session, warehouse_id, attempt)
    except Exception as exc:  # noqa: BLE001 — the create's own failure is what the caller is told
        log.warning("warehouse_claim_not_withdrawn", extra={"warehouse": warehouse_id, "error": str(exc)[:300]})
        return
    if not withdrawn:
        # Every create refused before it held the row ends here.
        log.debug("warehouse_claim_already_gone", extra={"warehouse": warehouse_id, "attempt": attempt})


class _Taken(BaseModel):
    """The row a create holds: a standing warehouse, one deleted with its data kept, or the create's own claim."""

    model_config = ConfigDict(frozen=True)

    held: WarehouseRecord

    @property
    def standing(self) -> WarehouseRecord | None:
        """The warehouse, or `None` for one that is new or deleted."""
        return self.held if self.held.deleted_at is None else None


async def _refuse_a_taken_id_or_bucket(database: Database, wanted: WantedWarehouse, *, settings: Settings, owner: Caller | None, attempt: str) -> _Taken:
    """Hold the warehouse's row for this create, or refuse it before anything touches the store.

    A warehouse deleted with its data kept still holds its id and its bucket, so no other project can register a bucket
    that holds this project's data. A create of the same id, project and bucket brings it back. A refused create leaves no
    hold.

    Raises:
        NamespaceAlreadyExistsError: The id or the bucket is another warehouse's, or the warehouse has another bucket.
        PermissionDeniedError: Git declares the warehouse, and the create does not claim it.
        NotDeclaredByGitError: The create claims a warehouse git does not declare, without adopting it.
        InvalidInputError: The bucket is reserved.
        UnsupportedOperationError: The standing warehouse names another store, and the create names none.
        ProjectNotFoundError: The project is gone, or it is being deleted.
        ConcurrentModificationError: Another request is creating or deleting the warehouse, or held its row too long.
    """
    warehouse_id, bucket = wanted.id, wanted.bucket
    # A warehouse on a reserved bucket would put the data of every project under this one's rules.
    if bucket in settings.reserved_bucket_set:
        raise InvalidInputError(
            f"bucket {bucket!r} is reserved platform storage (the catalog root or registry, or a platform bucket) and cannot back a warehouse"
        )
    async with database.filing() as session, waiting_at_most(session, what=f"warehouse {warehouse_id!r}"):
        # Holding the project's row makes a delete of the project wait, and then find this claim.
        if await project_registry.hold_project(session, wanted.project) is None:
            raise hierarchy.project_not_found(wanted.project)
        await warehouses.file_claim(session, wanted, attempt=attempt)
        held = await warehouses.warehouse_row(session, warehouse_id)
        holder = await warehouses.bucket_holder(session, bucket)
        if (taken := _taken_by(held, holder, wanted)) is not None:
            raise taken
        if held is None:
            # The row that met the insert was gone by the read.
            raise ConcurrentModificationError(f"warehouse {warehouse_id!r} was being created or deleted as this create claimed it; retry")
        # Making the bucket and marking it are two calls, and a create that read the bucket between them would take it for
        # one that belongs to nobody. So only the holder of the row touches the store.
        if held.holding_attempt != attempt:
            raise ConcurrentModificationError(f"a create of warehouse {warehouse_id!r} is in progress; retry")
        obj = fga_ids.warehouse_object(warehouse_id)
        if wanted.claim is None:
            refuse_what_git_declares(held.managed_by, obj=obj, token=owner)
        judge_claim(held.managed_by, wanted.claim, obj=obj)
        # The bucket is always made in the estate's store, whatever store the standing row names.
        taken_by = _Taken(held=held)
        if taken_by.standing is not None and wanted.endpoint is None:
            require_estate_store(taken_by.standing.endpoint, estate=settings.s3_endpoint, subject=f"warehouse {warehouse_id!r}")
    return taken_by


def _taken_by(
    held: WarehouseRecord | None, holder: WarehouseRecord | None, wanted: WantedWarehouse
) -> NamespaceAlreadyExistsError | ConcurrentModificationError | None:
    """The refusal of a create whose id is held by `held` and its bucket by `holder`, or `None` when it may go on."""
    if held is not None and held.is_being_deleted:
        return ConcurrentModificationError(f"warehouse {wanted.id!r} is being deleted; create it once its delete has finished")
    # The caller was authorized on the project it named. Without this check, an administrator of any project could take
    # over another project's warehouse by naming its id.
    if held is not None and held.project != wanted.project and held.is_claim:
        return NamespaceAlreadyExistsError(f"warehouse {wanted.id!r} is being created in another project")
    if held is not None and held.project != wanted.project:
        return NamespaceAlreadyExistsError(f"warehouse {wanted.id!r} is already registered to another project")
    # Moving a warehouse to another bucket would leave the data in the old one held by nothing.
    if held is not None and held.bucket != wanted.bucket and held.is_claim:
        return NamespaceAlreadyExistsError(f"warehouse {wanted.id!r} is being created on bucket {held.bucket!r}, and a warehouse keeps its bucket")
    if held is not None and held.bucket != wanted.bucket:
        return NamespaceAlreadyExistsError(
            f"warehouse {wanted.id!r} is the warehouse of bucket {held.bucket!r}, and a warehouse keeps its bucket: create it on "
            f"{held.bucket!r}, or delete it with ?purge_bucket=true first"
        )
    # The same takeover through the bucket, which the caller names too.
    if holder is not None and holder.id != wanted.id:
        if holder.project != wanted.project and holder.is_claim:
            return NamespaceAlreadyExistsError(f"bucket {wanted.bucket!r} is claimed by a create under way in another project")
        if holder.project != wanted.project:
            return NamespaceAlreadyExistsError(f"bucket {wanted.bucket!r} is already registered to another project's warehouse")
        if holder.is_claim:
            return NamespaceAlreadyExistsError(f"bucket {wanted.bucket!r} is claimed by a create of warehouse {holder.id!r}: a bucket backs one warehouse")
        kept = " and keeps its bytes since it was deleted; delete it with ?purge_bucket=true to free the bucket" if holder.deleted_at is not None else ""
        return NamespaceAlreadyExistsError(f"bucket {wanted.bucket!r} backs warehouse {holder.id!r}{kept}: a bucket backs one warehouse")
    return None


async def _require_a_conforming_store(
    settings: CatalogStorageSettings, vendor: CredentialVendor, root_uri: str, *, warehouse_id: str, author: Author | None
) -> None:
    """Test the bucket's store before the warehouse is written.

    Lance commits are safe only on a store that refuses a second conditional write, and credentials are confined only by one
    that applies their policy. A store that ignores either answers every write with success, so nothing else would show it.
    A deployment that issues no storage credentials skips the checks, and the store passes.

    Raises:
        InvalidInputError: The store failed a check.
        ServiceUnavailableError: The store, or the service that issues its credentials, could not be asked.
    """
    bucket = split_s3_uri(root_uri)[0]
    creator = role_session_name(author.subject if author is not None else ANONYMOUS)
    probe = partial(storage_probe.run_scope_probe, root_uri, vendor=vendor, store_endpoint=settings.s3_endpoint, session_name=creator)
    report = summarize_probe(await run_in_threadpool(probe))
    failed = [c.name for c in report.checks if c.outcome == "fail"]
    details = {c.name: c.detail[:300] for c in report.checks if c.outcome == "fail"}
    if broken := [name for name in failed if name in _CONFORMANCE_CHECKS]:
        log.warning("warehouse_store_failed_probe", extra={"warehouse": warehouse_id, "bucket": bucket, "failed": broken, "details": details})
        raise InvalidInputError(
            f"warehouse {warehouse_id!r} was not registered: its object store failed the storage probe ({', '.join(broken)}). "
            "A Lance warehouse needs a store that enforces vended-credential scope, refuses a second conditional write, "
            "refuses a writer's credential the final manifest and every put under _refs/, and takes the encryption its "
            "vends name (the catalog's role granted kms:Decrypt and kms:GenerateDataKey on the key)."
        )
    if failed:
        log.warning("warehouse_store_unprobed", extra={"warehouse": warehouse_id, "bucket": bucket, "failed": failed, "details": details})
        raise ServiceUnavailableError(f"warehouse {warehouse_id!r} was not registered: its object store could not be probed ({', '.join(failed)}); retry")


async def _write(
    request: Request,
    context: AuthzContext,
    wanted: WantedWarehouse,
    *,
    database: Database,
    author: Author | None,
    judged: WarehouseRecord,
    owe: Callable[[AsyncSession, WarehouseRecord | None, WarehouseRecord], Awaitable[list[OwedEvent | None]]],
) -> tuple[WarehouseRecord | None, WarehouseRecord, list[OwedEvent | None]]:
    """Write the warehouse, its root namespace, its grants and the events that announce it, in one transaction.

    The database row is written first, so that of two creates racing for one bucket the loser has written nothing else.
    `judged` is the row the create holds, and `owe` is given the warehouse that was replaced (`None` for a new one) and the
    one written. The grants of a new warehouse are taken back when the create fails.

    Raises:
        ProjectNotFoundError: The project is gone, or it is being deleted.
        ConcurrentModificationError: Another request held the row too long, or took this create's hold over.
    """
    obj = fga_ids.warehouse_object(wanted.id)

    async def write(session: AsyncSession) -> tuple[tuple[WarehouseRecord | None, WarehouseRecord], bool]:
        replaced, record, new = await _put_row(session, wanted, judged=judged)
        ns_conn = await namespace_for_root(request, context.settings, record.root_uri, endpoint=record.endpoint)
        await run_in_threadpool(warehouses.ensure_catalog_row, ns_conn, wanted.id)
        return (replaced, record), new

    async def grant(written: tuple[WarehouseRecord | None, WarehouseRecord]) -> None:
        # A warehouse declared in git has no owner of its own. Its project's administrators own it through the project.
        record = written[1]
        if context.token is not None and wanted.claim is None:
            await warehouse_grants.seed_warehouse(context, warehouse_id=record.id, project=record.project)
        elif author is not None:
            await warehouse_grants.converge_warehouse_grants(
                context.client, context.settings, warehouse_id=record.id, project=record.project, actor=author.subject
            )

    async def stands(session: AsyncSession) -> bool:
        return await warehouse_records.get_warehouse(session, wanted.id) is not None

    async def take_back() -> None:
        actor = author.subject if author is not None else ANONYMOUS
        await object_grants.take_back_created(context.settings, context.client, obj=obj, actor=actor)

    async def owing(
        session: AsyncSession,
        written: tuple[WarehouseRecord | None, WarehouseRecord],
        *,
        granted: None,  # noqa: ARG001
    ) -> list[OwedEvent | None]:
        return await owe(session, *written)

    (replaced, record), _new, _granted, owed = await granted_creates.create_with_grants(
        database, key=obj, write=write, grant=grant, stands=stands, take_back=take_back, owe=owing
    )
    return replaced, record, owed


async def _put_row(session: AsyncSession, wanted: WantedWarehouse, *, judged: WarehouseRecord) -> tuple[WarehouseRecord | None, WarehouseRecord, bool]:
    """Write the warehouse's row. Answers the warehouse replaced, the one written, and whether it is new.

    Raises:
        ProjectNotFoundError: The project is gone, or it is being deleted.
        NotDeclaredByGitError: The create claims a warehouse git does not declare, without adopting it.
        PermissionDeniedError: The create claims nothing, and git has declared the warehouse since it was read.
        ConcurrentModificationError: This create's hold ended before it could write.
    """
    # Holding the project's row makes a delete of the project wait, and then find this warehouse.
    if await project_registry.hold_project(session, wanted.project) is None:
        raise hierarchy.project_not_found(wanted.project)
    lapsed = ConcurrentModificationError(f"warehouse {wanted.id!r} was taken over by another create while this one ran; retry")
    if judged.deleted_at is None:
        if (converged := await warehouses.converge(session, wanted, judged=judged)) is None:
            raise lapsed
        replaced, record = converged
        return replaced, record, False
    if (removed := await warehouses.remove_deleted(session, wanted, judged=judged)) is None:
        raise lapsed
    judge_claim(removed.managed_by, wanted.claim, obj=fga_ids.warehouse_object(wanted.id))
    if (record := await warehouses.add(session, wanted)) is None:
        raise InternalError(f"warehouse {wanted.id!r} was held by this create and then found taken")
    return None, record, True


@management_router.get("", response_model_exclude_none=True)
async def list_warehouses(
    *, context: AuthzContextDep, database: DatabaseDep, tokens: ListingTokensDep, limit: ListLimit, page_token: str | None = None
) -> WarehouseListing:
    """List the warehouses the caller may see, oldest first.

    Only those the caller holds `can_get_metadata` on are answered. A page may be short, or empty, while more warehouses
    follow: read on while the answer has a `page_token`.
    """
    authz = decisions.authorization(context)
    seen = await visible_pages.seen_by(authz, "warehouse")
    among = None if seen is None else {fga_ids.warehouse_id(obj) for obj in seen}

    async def fetch(after: ListingKey | None, size: int) -> list[tuple[ListingKey, WarehouseRecord]]:
        async with database.reading() as session:
            found = await warehouses.warehouse_page(session, after=after, limit=size, among=among)
        return [(warehouses.listing_key(record), record) for record in found]

    async def judged_on(records: Sequence[WarehouseRecord]) -> list[str | None]:
        return [fga_ids.warehouse_object(record.id) for record in records]

    page, last = await visible_pages.judged_rows(
        authz,
        relation=visible_pages.LISTING_RELATION,
        fetch=fetch,
        objects_of=judged_on,
        among=seen,
        after=tokens.read(_LISTING, page_token, ListingKey),
        limit=limit,
    )
    estate = context.settings.trash_grace_days
    return WarehouseListing(warehouses=[WarehouseResponse.of(record, estate=estate) for record in page], page_token=tokens.seal(_LISTING, last))


@management_router.get("/{warehouse_id}", response_model_exclude_none=True)
async def get_warehouse(*, warehouse_id: str, context: AuthzContextDep, database: DatabaseDep) -> WarehouseResponse:
    """Read a warehouse.

    Requires `can_get_metadata` on the warehouse. One that is managed by a declaration can also be read by the identity that
    applies the declaration. Refused with 404 when the caller may read it and it does not exist.
    """
    standing = partial(hierarchy.standing_warehouse, database, warehouse_id)
    obj = fga_ids.warehouse_object(warehouse_id)
    doors = [decisions.Right(relation="can_get_metadata", obj=obj)]
    await admit_read(context, obj=obj, doors=doors, verb=DECLARES_WAREHOUSES, standing=standing)
    if (record := await standing()) is None:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
    return WarehouseResponse.of(record, estate=context.settings.trash_grace_days)


@management_router.get("/{warehouse_id}/trash", response_model_exclude_none=True)
async def list_warehouse_trash(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    tokens: ListingTokensDep,
    limit: ListLimit,
    namespace: Annotated[str | None, Query(description="List only what was dropped beneath this namespace name.")] = None,
    page_token: str | None = None,
) -> TrashListing:
    """List the dropped tables and namespaces of a warehouse.

    Requires `can_get_metadata` on the warehouse, and answers only the dropped objects the caller holds it on too, by name.
    Each entry has the name and `uuid` that an undrop takes, and the time after which it cannot be restored. A page may be
    short, or empty, while more objects follow: read on while the answer has a `page_token`.

    Refused with 403 when the warehouse does not exist, as without the permission.
    """
    await door_gates.require_relation(context, relation="can_get_metadata", obj=fga_ids.warehouse_object(warehouse_id))
    async with database.reading() as session:
        record = await warehouse_records.get_warehouse(session, warehouse_id)
    if record is None:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
    beneath = namespace or warehouse_id
    # Postgres refuses a text that holds a NUL.
    if (beneath != warehouse_id and not beneath.startswith(f"{warehouse_id}{CATALOG_DELIMITER}")) or "\x00" in beneath:
        return TrashListing(objects=[], page_token=None)

    async def fetch(after: trash_doors.ListingKey | None, size: int) -> list[tuple[trash_doors.ListingKey, TrashRecord]]:
        async with database.reading() as session:
            found = await trash.page_beneath(session, beneath, after=(after.name, after.uuid) if after is not None else None, limit=size)
        return [(trash_doors.ListingKey.of(r), r) for r in found]

    async def judged_on(records: Sequence[TrashRecord]) -> list[str | None]:
        return [fga_ids.object_of(r.kind, r.uuid) for r in records]

    page, last = await visible_pages.judged_rows(
        decisions.authorization(context),
        relation="can_get_metadata",
        fetch=fetch,
        objects_of=judged_on,
        after=tokens.read(_TRASH_LISTING, page_token, trash_doors.ListingKey),
        limit=limit,
    )
    return TrashListing(objects=[trash_doors.entry(r) for r in page], page_token=tokens.seal(_TRASH_LISTING, last))


async def _set_warehouse_status(
    warehouse_id: str,
    status: WarehouseStatus,
    *,
    context: AuthzContext,
    database: Database,
    control: CatalogControl,
) -> WarehouseResponse:
    """Authorize the caller on the warehouse's own project, and set its status.

    A caller without the permission is told the warehouse does not exist, so that nobody can find out which ids do.
    """
    async with database.reading() as session:
        record = await warehouse_records.get_warehouse(session, warehouse_id)
    if record is None:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")

    async def may_create() -> None:
        try:
            await door_gates.require_can_create_warehouse(context, project=record.project)
        except PermissionDeniedError as exc:
            raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=fga_ids.warehouse_object(warehouse_id), verb=DECLARES_WAREHOUSES, at_its_door=may_create)
    updated = await change_warehouse_status(database, control, warehouse_id, status=status, actor=actor_of(context.token), judged=record)
    return WarehouseResponse.of(updated, estate=context.settings.trash_grace_days)


async def change_warehouse_status(
    database: Database, control: CatalogControl, warehouse_id: str, *, status: WarehouseStatus, actor: str | None, judged: WarehouseRecord | None = None
) -> WarehouseRecord:
    """Set a warehouse's status and announce a change of it, in one transaction, for a caller already authorized.

    Raises:
        WarehouseNotFoundError: The warehouse does not exist.
    """
    async with database.writing() as session:
        written = await warehouses.set_status(session, warehouse_id, status=status, judged=judged)
        if written is None:
            raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
        before, after = written
        if before.status == after.status:
            return after
        owed = await owe_control(
            control,
            session,
            action="warehouse_deactivated" if status is WarehouseStatus.DEACTIVATED else "warehouse_activated",
            object_type="warehouse",
            object_id=fga_ids.warehouse_object(warehouse_id),
            actor=actor,
        )
    log.info("warehouse_status_changed", extra={"warehouse": warehouse_id, "status": status})
    await control.send(owed)
    return after


@management_router.post("/{warehouse_id}/deactivate", response_model_exclude_none=True)
async def deactivate_warehouse(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> WarehouseResponse:
    """Suspend a warehouse.

    Requires `can_create_warehouse` on its project. Until it is activated again, every operation on a namespace or table in
    it is refused with 403, except revoking a grant. Its data and grants stay. A warehouse that is already suspended is
    answered as it is.

    Refused with 404 when the warehouse does not exist or the caller lacks the permission, and with 403 when it is managed by
    a declaration, which only the identity that applies the declaration may change.
    """
    return await _set_warehouse_status(warehouse_id, WarehouseStatus.DEACTIVATED, context=context, database=database, control=control)


@management_router.post("/{warehouse_id}/activate", response_model_exclude_none=True)
async def activate_warehouse(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> WarehouseResponse:
    """Put a suspended warehouse back in use.

    Requires `can_create_warehouse` on its project. A warehouse that is already active is answered as it is.

    Refused with 404 when the warehouse does not exist or the caller lacks the permission, and with 403 when it is managed by
    a declaration, which only the identity that applies the declaration may change.
    """
    return await _set_warehouse_status(warehouse_id, WarehouseStatus.ACTIVE, context=context, database=database, control=control)


async def _require_project_admin(context: AuthzContext, *, project: str) -> None:
    """Refuse a caller who does not administer the project."""
    await door_gates.require_relation(context, relation="can_administer", obj=fga_ids.project_object(project))


async def changeable_warehouse(warehouse_id: str, context: AuthzContextDep, database: DatabaseDep) -> WarehouseRecord:
    """The warehouse, for a caller who may change it.

    That is an administrator of its project, or, for a warehouse git declares, the identity that applies the declaration. Any
    other caller is told the warehouse does not exist, so that nobody can find out which ids do.

    Raises:
        InvalidInputError: The id is malformed.
        WarehouseNotFoundError: The warehouse does not exist, or the caller may not administer its project.
        PermissionDeniedError: The caller administers the project, and git declares the warehouse.
    """
    _validate_id(warehouse_id, what="warehouse id")
    async with database.reading() as session:
        record = await warehouse_records.get_warehouse(session, warehouse_id)
    return await _changeable(record, warehouse_id, context)


async def _changeable(record: WarehouseRecord | None, warehouse_id: str, context: AuthzContext) -> WarehouseRecord:
    """The record, for a caller who may change it as `changeable_warehouse` says."""
    if record is None:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")

    async def administers() -> None:
        try:
            await _require_project_admin(context, project=record.project)
        except PermissionDeniedError as exc:
            raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=fga_ids.warehouse_object(warehouse_id), verb=DECLARES_WAREHOUSES, at_its_door=administers)
    return record


ChangeableWarehouseDep = Annotated[WarehouseRecord, Depends(changeable_warehouse)]


@management_router.post("/{warehouse_id}/release", response_model_exclude_none=True)
async def release_warehouse(
    record: Annotated[WarehouseRecord, Depends(changeable_warehouse)], context: AuthzContextDep, database: DatabaseDep
) -> WarehouseResponse:
    """Stop managing a warehouse by a declaration.

    Requires `can_declare_warehouses` on the estate. The warehouse keeps its namespaces, data, grants, status and protection,
    and from then on its project's administrators change and delete it. A warehouse that no declaration manages is answered
    as it is, to an administrator of its project.

    Refused with 403 when the caller administers the project and the warehouse is managed by a declaration, 404 when the
    warehouse does not exist or the caller may not change it, and 409 while it is being deleted.
    """
    if record.managed_by is None:
        return WarehouseResponse.of(record, estate=context.settings.trash_grace_days)
    async with database.writing() as session:
        released = await warehouses.release(session, record.id)
        await declaration.forget_grants_on(session, fga_ids.warehouse_object(record.id))
    if released is None:
        raise WarehouseNotFoundError(f"warehouse not found: {record.id}")
    log.info("warehouse_released", extra={"warehouse": record.id, "by": caller_subject(context.token)})
    return WarehouseResponse.of(released, estate=context.settings.trash_grace_days)


@management_router.post("/{warehouse_id}/protection", response_model_exclude_none=True)
async def set_warehouse_protection(
    *,
    warehouse_id: str,
    body: SetProtectionRequest,
    record: ChangeableWarehouseDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> ProtectionResponse:
    """Protect a warehouse from being deleted, or stop protecting it.

    Requires `can_administer` on its project. While it is protected, deleting it is refused with 409 unless the request sends
    `force=true`. Protecting it again keeps the name of who did so first.

    Refused with 404 when the warehouse does not exist or the caller lacks the permission, and with 403 when it is managed by
    a declaration, which only the identity that applies the declaration may change.
    """
    actor = actor_of(token)
    change = ProtectionChange(protected=body.protected, by=record_actor_of(token))
    await protect_warehouse(database, control, warehouse_id, project=record.project, change=change, actor=actor, judged=record)
    return ProtectionResponse(id=warehouse_id, protected=body.protected)


async def protect_warehouse(
    database: Database,
    control: CatalogControl,
    warehouse_id: str,
    *,
    project: str,
    change: ProtectionChange,
    actor: str | None,
    judged: WarehouseRecord | None = None,
) -> None:
    """Set a warehouse's protection and announce a change of it, in one transaction, for a caller already authorized.

    Raises:
        WarehouseNotFoundError: The project has no such warehouse.
    """
    async with database.writing() as session:
        written = await warehouses.set_protection(session, warehouse_id, project=project, change=change, judged=judged)
        if written is None:
            raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
        if not _protection_changed(*written):
            return
        owed = await _owe_protection(control, session, warehouse_id=warehouse_id, actor=actor, protected=change.protected)
    log.info("warehouse_protection_set", extra={"warehouse": warehouse_id, "protected": change.protected})
    await control.send(owed)


async def _owe_protection(control: CatalogControl, session: AsyncSession, *, warehouse_id: str, actor: str | None, protected: bool) -> OwedEvent | None:
    """Record, in the session's transaction, the event of a change of protection."""
    return await owe_control(
        control,
        session,
        action="warehouse_protected" if protected else "warehouse_unprotected",
        object_type="warehouse",
        object_id=fga_ids.warehouse_object(warehouse_id),
        actor=actor,
    )


async def _cascade_subtrees(ns: LanceNamespace, held: list[str], *, database: Database, force: bool) -> list[warehouse_removal.NamespaceSubtree]:
    """List everything in the warehouse's namespaces, and refuse when any of it is protected and `force` is not set.

    All of it is listed and checked before anything is removed. A namespace that went since is kept with an empty subtree, so
    that the delete still ends the records the catalog holds for it.
    """
    subtrees: list[warehouse_removal.NamespaceSubtree] = []
    for name in held:
        segments = parse_identifier(name)
        try:
            namespace = await objects.standing(ns, database, "namespace", segments=segments)
            listed = await run_in_threadpool(namespace_subtrees.collect_descendants, ns, segments)
        except NamespaceNotFoundError:
            subtrees.append(warehouse_removal.NamespaceSubtree(segments=segments, uuid=None, descendants=[], unidentified=[]))
            continue
        found = await objects.identify_descendants(ns, database, listed)
        subtrees.append(
            warehouse_removal.NamespaceSubtree(segments=segments, uuid=namespace.uuid, descendants=found.identified, unidentified=found.unidentified)
        )
    doomed = [item for subtree in subtrees for item in subtree.guarded]
    await hierarchy.require_descendants_unprotected(database, doomed, force=force)
    return subtrees


def _a_refusal(exc: BaseException) -> bool:
    """Whether a check refused the step before it changed anything, and no store or landed step failed."""
    return isinstance(exc, LanceNamespaceError) and not isinstance(exc, request_lease.ChangeLanded) and status_for(int(exc.code)) < 500


@management_router.delete("/{warehouse_id}")
async def delete_warehouse(
    *,
    warehouse_id: str,
    keyed: idem.KeyedDoorDep,
    request: Request,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    uuids: ObjectUuidsDep,
    cascade: bool = False,
    purge_bucket: bool = False,
    force: bool = False,
) -> DeleteWarehouseResponse:
    """Delete a warehouse.

    Requires `can_administer` on its project. The warehouse must be empty and unprotected, unless the request says otherwise:

    - `cascade=true` removes its namespaces and tables with it, and what is in its trash can no longer be restored.
    - `purge_bucket=true` deletes the bucket and all its data for good. Without it the bucket and the data stay, and
      both the id and the bucket stay reserved: creating the same warehouse again brings it back, and deleting it again
      with `purge_bucket=true` frees them.
    - `force=true` also deletes a protected warehouse and, with `cascade=true`, the protected namespaces and tables in
      it.

    A warehouse that is managed by a declaration is deleted only by the identity that applies the declaration, and only when
    it is empty: these three options are refused with 400 for it.

    When the object store says that the warehouse's bucket does not exist, `cascade=true` removes the tables, grants and
    trash from the catalog's own records, and `bucket_missing` in the answer is true. Data of dropped tables that was still
    to be deleted is gone with the bucket and does not hold the delete. `purge_bucket=true` then finds nothing to delete, and
    frees the id and the bucket. While the store does not answer, or refuses the catalog, nothing is deleted.

    A table that the catalog records and the bucket no longer lists, as when the bucket was deleted and made again, is
    removed the same way with `cascade=true`. Without it the delete is refused with 409, and `holds` names the table, or
    only the namespaces that the bucket does list when there are any.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request, and with 409 when it is not known whether the
    first attempt finished: look at the warehouse, then use a new key.

    Refused with 404 when the warehouse does not exist or the caller lacks the permission, and with 409 when it or something
    in it is protected, which `protected` in the error names, or when it still holds something, which `holds` lists:
    namespaces, tables, objects in the trash, or, without `purge_bucket`, data of dropped tables that is still to be
    deleted. A purge of a bucket that exists is refused with 409 when a clone outside the warehouse reads one of its
    tables. 409 with code 14 means that another request is creating, changing or deleting it.

    A refusal changes nothing, unless another delete took this one over half way (code 14): that one then finishes it. A
    delete that fails half way is answered with 503, and the error lists what was removed (`namespaces_dropped`,
    `tables_removed`, `trash_ended`). What is left keeps its grants, and nothing new can be added to the warehouse. Send
    the request again to finish.
    """
    # Before the warehouse is read, so that a delete sent twice never removes one created under the id in between.
    converge = await keyed.begin(target=fga_ids.warehouse_object(warehouse_id), takeover="unknown")
    if converge.replay is not None:
        return DeleteWarehouseResponse.model_validate(converge.replay.body)
    record = await _to_delete(warehouse_id, context, database, purge_bucket=purge_bucket)
    if record.managed_by == GIT and (cascade or purge_bucket or force):
        # The identity that applies the declaration holds no permission on what is in the warehouse.
        raise InvalidInputError(
            f"warehouse {warehouse_id!r} is declared in git, so its delete takes no `cascade`, `purge_bucket` or `force`: it ends an empty, "
            "unprotected warehouse and keeps its bucket. Release it to its own doors to delete what it holds"
        )
    so = context.settings.storage_options()
    asked = _DeleteAsked(warehouse_id=warehouse_id, cascade=cascade, purge_bucket=purge_bucket, force=force)
    plan = await _planned(record, asked, request=request, context=context, database=database)
    run = await _start_delete(database, record, by=caller_subject(context.token), purging=purge_bucket)
    ns_conn = plan.ns_conn
    async with run.handed_back_on_failure():
        if plan.bucket_missing and not await run_in_threadpool(warehouses.bucket_is_missing, record.bucket, so):
            raise ConcurrentModificationError(f"the bucket of warehouse {warehouse_id!r} was missing and exists again; retry")
        delete = _WarehouseDelete(
            warehouse_id=warehouse_id,
            project=record.project,
            bucket=record.bucket,
            status=record.status,
            purge_bucket=purge_bucket,
            force=force,
            so=so,
            run=run,
            subtrees=plan.subtrees,
            trashed=plan.trashed,
            lost=plan.lost,
            bucket_missing=plan.bucket_missing,
            in_estate_store=plan.in_estate_store,
        )
        announced = await _what_the_delete_announces(delete, announcer=announcer, token=context.token, uuids=uuids)
        async with announcer.announcing(
            door="delete_warehouse", target=fga_ids.warehouse_object(warehouse_id), announcements=[*announced.detached.values(), announced.deleted]
        ) as filing:
            steps = _cascade_the_delete(delete, ns_conn, context=context, owe=partial(_owe_the_end, filing=filing, announced=announced))
            landed, owed = await _run_the_cascade(steps, delete, announced=announced, filing=filing)

            log.info(
                "warehouse_deleted",
                extra={
                    "warehouse": warehouse_id,
                    "project": delete.project,
                    "bucket": delete.bucket,
                    "namespaces_dropped": landed.namespaces_dropped,
                    "tables_removed": landed.tables_removed,
                    "trash_ended": landed.trash_ended,
                    "tuples_revoked": landed.revoked,
                    "bucket_missing": delete.bucket_missing,
                    "bucket_purged": purge_bucket,
                    "objects_purged": landed.purged,
                    "forced": force,
                },
            )
            await filing.sent(owed)
    answer = DeleteWarehouseResponse(
        id=warehouse_id,
        bucket=delete.bucket,
        namespaces_dropped=landed.namespaces_dropped,
        tables_removed=landed.tables_removed,
        tuples_revoked=landed.revoked,
        bucket_missing=delete.bucket_missing,
        bucket_purged=purge_bucket,
        objects_purged=landed.purged,
    )
    await converge.remember(200, answer)
    return answer


async def _start_delete(database: Database, record: WarehouseRecord, *, by: str, purging: bool) -> DeleteRun:
    """Mark the warehouse as being deleted, before anything is removed, so that no create or other delete touches it.

    Raises:
        ConcurrentModificationError: The warehouse changed since it was read, or another request is creating or deleting it.
    """
    attempt = delete_runs.new_attempt()
    async with database.writing() as session, waiting_at_most(session, what=f"warehouse {record.id!r}"):
        if await warehouses.mark_deleting(session, record, by=by, purging=purging, attempt=attempt) is None:
            raise ConcurrentModificationError(
                f"warehouse {record.id!r} changed while it was deleted, a create of it is under way, or another delete of it runs; retry"
            )
    return DeleteRun(kind="warehouse", object_id=record.id, attempt=attempt, database=database, set_the_mark=record.deleting_by is None)


async def _to_delete(warehouse_id: str, context: AuthzContext, database: Database, *, purge_bucket: bool) -> WarehouseRecord:
    """The warehouse to delete, for a caller who may change it. With `purge_bucket`, also one deleted with its data kept.

    Raises:
        InvalidInputError: The id is malformed.
        WarehouseNotFoundError: The warehouse does not exist, or the caller may not administer its project.
        PermissionDeniedError: The caller administers the project, and git declares the warehouse.
    """
    _validate_id(warehouse_id, what="warehouse id")
    async with database.reading() as session:
        record = await (warehouses.warehouse_row if purge_bucket else warehouse_records.get_warehouse)(session, warehouse_id)
    # A create's claim may name a bucket the create was never allowed to take, which a purge would empty.
    return await _changeable(None if record is not None and record.is_claim else record, warehouse_id, context)


async def _owe_the_end(session: AsyncSession, landed: _Landed, *, filing: Filing, announced: _DeleteAnnouncements) -> OwedEvent | None:
    """Record the event of the warehouse's end, with what was really dropped and purged, under the planned event's id."""
    planned = announced.planned
    actual = planned.model_copy(update={"extra": {**planned.extra, "namespaces_dropped": landed.namespaces_dropped, "objects_purged": landed.purged}})
    return await filing.owe(session, announced.deleted.model_copy(update={"message": ControlMessage(event=actual)}))


async def _run_the_cascade(
    steps: AsyncGenerator[_Step], delete: _WarehouseDelete, *, announced: _DeleteAnnouncements, filing: Filing
) -> tuple[_Landed, OwedEvent | None]:
    """Run the steps of a delete and announce each table it detaches. Answers what landed and the event owed for the end.

    Raises:
        PartiallyAppliedError: A step failed after others landed, or in a way that may have landed itself.
        AttemptTakenOverError: Another request runs the delete now.
        LanceNamespaceError: A check refused the first step, and nothing changed.
    """
    landed = _Landed()
    owed: OwedEvent | None = None
    try:
        async with aclosing(steps):
            async for step in steps:
                landed = landed.added(step.landed)
                owed = step.owed or owed
                await _announce_a_detached_table(step, announced=announced, filing=filing)
    except Exception as exc:
        if isinstance(exc, fga_writes.RevokeInterruptedError):
            landed = landed.added(_Landed(revoked=len(exc.removed)))
        if isinstance(exc, AttemptTakenOverError):
            log.warning("warehouse_delete_taken_over", extra={"warehouse": delete.warehouse_id, "landed": landed.model_dump()})
            raise
        if _a_refusal(exc) and landed == _Landed():
            delete.run.changed_nothing()
            raise
        raise _partially_deleted(landed, delete, exc) from exc
    return landed, owed


async def _announce_a_detached_table(step: _Step, *, announced: _DeleteAnnouncements, filing: Filing) -> None:
    """Announce the table the step detached, if it detached one."""
    if step.detached is not None:
        await filing.send(announced.detached[step.detached])


class _DeleteAsked(BaseModel):
    """What a warehouse delete request asks for."""

    model_config = ConfigDict(frozen=True)

    warehouse_id: str
    cascade: bool
    purge_bucket: bool
    force: bool


class _WarehouseDelete(BaseModel):
    """A delete that passed every check: what it removes, and the attempt that runs it."""

    model_config = ConfigDict(frozen=True)

    warehouse_id: str
    project: str
    bucket: str
    #: As it was when the delete was planned.
    status: WarehouseStatus
    purge_bucket: bool
    force: bool
    so: StorageOptions
    run: DeleteRun
    subtrees: list[warehouse_removal.NamespaceSubtree]
    trashed: list[TrashRecord]
    lost: list[TableRow]
    bucket_missing: bool
    in_estate_store: bool

    @property
    def database(self) -> Database:
        """The database that holds the rows of the warehouse and its objects."""
        return self.run.database


#: A table's name and uuid, `None` for one that has none. A lost table and one made after it can share the name.
type _TableKey = tuple[tuple[str, ...], str | None]


class _DeleteAnnouncements(BaseModel):
    """The events a delete files before it changes anything."""

    model_config = ConfigDict(frozen=True)

    #: One per table the delete means to detach.
    detached: dict[_TableKey, Announcement]
    planned: CatalogControlEvent
    deleted: Announcement


class _Landed(BaseModel):
    """What a delete has removed so far."""

    model_config = ConfigDict(frozen=True)

    namespaces_dropped: list[str] = []
    tables_removed: list[str] = []
    trash_ended: list[str] = []
    revoked: int = 0
    #: Whether the warehouse's own entry left its index. No namespace can be created in it without one.
    entry_removed: bool = False
    bucket_purged: bool = False
    purged: int = 0

    def added(self, step: _Landed) -> _Landed:
        """This and what the step removed."""
        return _Landed(
            namespaces_dropped=[*self.namespaces_dropped, *step.namespaces_dropped],
            tables_removed=[*self.tables_removed, *step.tables_removed],
            trash_ended=[*self.trash_ended, *step.trash_ended],
            revoked=self.revoked + step.revoked,
            entry_removed=self.entry_removed or step.entry_removed,
            bucket_purged=self.bucket_purged or step.bucket_purged,
            purged=self.purged + step.purged,
        )


class _Step(BaseModel):
    """One step of a delete that landed, with the table it detached, to be announced."""

    model_config = ConfigDict(frozen=True)

    landed: _Landed
    detached: _TableKey | None = None
    #: The event of the warehouse's end, on the last step.
    owed: OwedEvent | None = None


class _DeletePlan(BaseModel):
    """What a delete removes. `ns_conn` is `None` for a warehouse in another store, which is never opened."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ns_conn: SkipValidation[LanceNamespace | None]
    subtrees: list[warehouse_removal.NamespaceSubtree]
    trashed: list[TrashRecord]
    #: The tables the catalog has rows for and the warehouse's index does not name: all of them when `bucket_missing`.
    lost: list[TableRow]
    #: The store said that the warehouse's bucket does not exist.
    bucket_missing: bool
    #: The warehouse is in the estate's own store.
    in_estate_store: bool


async def _planned(record: WarehouseRecord, asked: _DeleteAsked, *, request: Request, context: AuthzContext, database: Database) -> _DeletePlan:
    """Plan the delete, telling the caller to retry when another request removes what is being read.

    Another delete may remove a listed table before it is described, or a manifest or the bucket itself before it is read.
    The last two look like a failure of the store (`InternalError` or `OSError`), so the warehouse's row decides which it was.

    Raises:
        ConcurrentModificationError: The warehouse or something in it was removed or changed meanwhile.
    """
    try:
        return await _plan_the_delete(record, asked, request=request, context=context, database=database)
    except (TableNotFoundError, NamespaceNotFoundError) as exc:
        raise ConcurrentModificationError(f"warehouse {record.id!r} changed while it was deleted; retry") from exc
    except (InternalError, OSError) as exc:
        async with database.reading() as session:
            changed = await warehouses.changed_under_its_delete(session, record)
        if changed:
            raise ConcurrentModificationError(f"warehouse {record.id!r} changed while it was deleted, or another delete of it runs; retry") from exc
        raise


async def _plan_the_delete(record: WarehouseRecord, asked: _DeleteAsked, *, request: Request, context: AuthzContext, database: Database) -> _DeletePlan:
    """Run every check of a delete before anything changes, and list what it removes.

    The refusals name what the warehouse holds, so the caller must already be authorized.
    """
    settings = context.settings
    warehouse_id = asked.warehouse_id
    hierarchy.require_not_protected(protected=record.protected, kind="warehouse", obj_id=warehouse_id, force=asked.force)

    # A warehouse in another store cannot be opened, so only its record goes.
    in_estate_store = names_the_estate_store(record.endpoint, estate=settings.s3_endpoint)
    # The store is asked before Lance opens the bucket, since Lance words a missing bucket and an unreachable store alike.
    bucket_missing = in_estate_store and await run_in_threadpool(warehouses.bucket_is_missing, record.bucket, settings.storage_options())
    # A new connection, since an older one fails on every read once its bucket was deleted and made again.
    opened = in_estate_store and not bucket_missing
    ns_conn = await namespace_for_root(request, settings, record.root_uri, endpoint=record.endpoint or None, renewed=True) if opened else None
    held = await warehouse_removal.namespaces_in(ns_conn, warehouse_id) if ns_conn is not None else []
    if held and not asked.cascade:
        raise hierarchy.ContainerHoldsError(
            f"warehouse '{warehouse_id}' still holds {len(held)} namespace(s): {', '.join(held)}. "
            f"Drop them first, or pass ?cascade=true to drop exactly those with the warehouse.",
            holds=list(held),
        )

    if asked.purge_bucket:
        warehouse_removal.require_bucket_purgeable(settings, record)

    # For a warehouse in another store, a cascade would send the estate's key to that host and a purge would empty the
    # estate's own bucket of the same name. A plain delete touches no store, and is how such a warehouse is removed.
    if asked.cascade or asked.purge_bucket:
        require_estate_store(record.endpoint, estate=settings.s3_endpoint, subject=f"warehouse {warehouse_id!r}")

    subtrees = await _cascade_subtrees(ns_conn, held, database=database, force=asked.force) if ns_conn is not None else []
    lost = await warehouse_removal.lost_tables(ns_conn, database, warehouse_id, subtrees=subtrees) if in_estate_store else []
    if in_estate_store:
        await _require_the_lost_may_go(lost, asked, subtrees=subtrees, bucket_missing=bucket_missing, context=context, database=database)
    async with database.reading() as session:
        trashed = await warehouses.trash_owned_by(session, warehouse_id)
    if not asked.cascade:
        _require_no_trash_to_give_up(record, trashed)
    # In a bucket that does not exist, no byte is left for a clone to read or for maintenance to delete.
    if asked.purge_bucket and not bucket_missing:
        await warehouse_removal.require_no_outside_clones(ns_conn, settings, subtrees=subtrees, lost=lost, trashed=trashed)
    elif not bucket_missing:
        _require_no_bytes_awaiting_the_purge(warehouse_id, trashed, status=record.status)
    return _DeletePlan(ns_conn=ns_conn, subtrees=subtrees, trashed=trashed, lost=lost, bucket_missing=bucket_missing, in_estate_store=in_estate_store)


async def _require_the_lost_may_go(
    lost: list[TableRow],
    asked: _DeleteAsked,
    *,
    subtrees: list[warehouse_removal.NamespaceSubtree],
    bucket_missing: bool,
    context: AuthzContext,
    database: Database,
) -> None:
    """Refuse the delete over what the catalog records in the warehouse and the bucket's index does not name.

    A lost namespace has no row that keeps its name, so it is named by its uuid. While the bucket exists it does not hold a
    plain delete: it is then what an unfinished drop of the namespace left, whose grants the delete ends.

    Raises:
        ContainerHoldsError: Without `cascade`, there are lost tables, or lost namespaces and no bucket.
        ProtectedTableError: Without `force`, a lost table is protected.
        ProtectedContainerError: Without `force`, a lost namespace is protected.
    """
    listed = {item.uuid for subtree in subtrees for item in subtree.guarded}
    beneath = await object_grants.namespaces_beneath(context, database, fga_ids.warehouse_object(asked.warehouse_id))
    namespaces = [uuid for uuid in beneath if uuid not in listed]
    named = [table.name for table in lost] or [fga_ids.namespace_object(uuid) for uuid in namespaces if bucket_missing]
    if named and not asked.cascade:
        raise hierarchy.ContainerHoldsError(
            f"the catalog records {len(named)} object(s) in warehouse '{asked.warehouse_id}' that its bucket "
            f"{'does not hold, since it does not exist' if bucket_missing else 'no longer lists'}: {', '.join(named)}. "
            "Pass ?cascade=true to remove them with the warehouse.",
            holds=named,
        )
    doomed = [GovernedObject(kind="table", segments=table.segments, uuid=table.uuid) for table in lost]
    await hierarchy.require_descendants_unprotected(database, doomed, force=asked.force)
    async with database.reading() as session:
        armed = await protections.armed_among(session, namespaces)
    for uuid in sorted(armed):
        hierarchy.require_not_protected(protected=True, kind="namespace", obj_id=uuid, force=asked.force)


def _require_no_trash_to_give_up(record: WarehouseRecord, trashed: Sequence[TrashRecord]) -> None:
    """Refuse a delete while the trash holds something that could be restored, or anything at all for one git declares.

    Raises:
        HeldInTrashError: The trash holds such objects, named in `holds`.
    """
    declared = record.managed_by == GIT
    waiting = sorted({entry.id for entry in trashed if declared or entry.is_restorable})
    if not waiting:
        return
    way_out = (
        "Its delete ends an empty warehouse: purge or undrop them first, or release the warehouse to its own doors."
        if declared
        else "Undrop them first, or pass ?cascade=true to end their recovery with the warehouse."
    )
    raise hierarchy.HeldInTrashError(
        f"warehouse '{record.id}'{' is declared in git and' if declared else ''} still holds {len(waiting)} dropped object(s) in its trash: "
        f"{', '.join(waiting)}. {way_out}",
        holds=waiting,
    )


def _require_no_bytes_awaiting_the_purge(warehouse_id: str, trashed: Sequence[TrashRecord], *, status: WarehouseStatus) -> None:
    """Refuse a delete that keeps the bucket while data of dropped tables is still to be deleted from it.

    Nothing would delete that data once the warehouse is gone, and a later register could attach it. Maintenance leaves
    the data of a deactivated warehouse alone, so there the caller is told to activate it.

    Raises:
        BytesAwaitingPurgeError: Such data is left. `holds` names the tables.
    """
    waiting = sorted(entry.id for entry in trashed if entry.is_residue)
    if waiting:
        way_out = (
            "Maintenance deletes nothing while the warehouse is deactivated: activate it and retry once they are gone"
            if status is WarehouseStatus.DEACTIVATED
            else "Retry once they are gone"
        )
        raise hierarchy.BytesAwaitingPurgeError(
            f"warehouse '{warehouse_id}' still holds the bytes of {len(waiting)} destroyed table(s), which maintenance has yet to delete: "
            f"{', '.join(waiting)}. {way_out}, or pass ?purge_bucket=true to delete them with the bucket.",
            holds=waiting,
        )


async def _what_the_delete_announces(delete: _WarehouseDelete, *, announcer: Announcer, token: Caller | None, uuids: ObjectUuids) -> _DeleteAnnouncements:
    """The events of a delete, built while what they name still exists.

    Nothing tells who ended a table, so when this request stops and another ends one of the tables, both are announced.
    """
    detached: dict[_TableKey, Announcement] = {}
    for subtree in delete.subtrees:
        for item in subtree.descendants:
            if item.kind == "table":
                detached[tuple(item.segments), item.uuid] = Announcement(
                    evidence=Unregistered(segments=item.segments, uuid=item.uuid, location=item.location),
                    message=announcer.marker(
                        item.segments,
                        author=token.subject if token is not None else None,
                        operation=DEREGISTER_TABLE,
                        uuids=await uuids.table(item.segments, uuid=item.uuid),
                    ),
                )
        for table in subtree.unidentified:
            detached[tuple(table.segments), None] = unidentified_table_deregistered(table.segments, location=table.location, actor=actor_of(token))
    for table in delete.lost:
        # The namespace's uuid was kept in the bucket.
        detached[tuple(table.segments), table.uuid] = Announcement(
            evidence=Unregistered(segments=table.segments, uuid=table.uuid, location=warehouse_removal.location_of(table)),
            message=announcer.marker(
                table.segments,
                author=token.subject if token is not None else None,
                operation=DEREGISTER_TABLE,
                uuids=DatasetUuids(table_uuid=table.uuid),
            ),
        )
    planned = CatalogControlEvent(
        action="warehouse_deleted",
        object_type="warehouse",
        object_id=fga_ids.warehouse_object(delete.warehouse_id),
        actor=actor_of(token),
        extra={
            "project": delete.project,
            "bucket": delete.bucket,
            "namespaces_dropped": [fga_ids.canonical_object_id(namespace) for subtree in delete.subtrees for namespace in subtree.namespaces],
            "bucket_purged": delete.purge_bucket,
            "objects_purged": 0,
        },
    )
    deleted = Announcement(evidence=WarehouseEnded(warehouse=delete.warehouse_id), message=ControlMessage(event=planned))
    return _DeleteAnnouncements(detached=detached, planned=planned, deleted=deleted)


async def _cascade_the_delete(
    delete: _WarehouseDelete, ns_conn: LanceNamespace | None, *, context: AuthzContext, owe: Callable[[AsyncSession, _Landed], Awaitable[OwedEvent | None]]
) -> AsyncGenerator[_Step]:
    """Remove what the warehouse holds, then its grants and its row, yielding each step as it lands.

    `owe` records the event of the end, given what landed before it, in the transaction that ends the row.
    """
    so_far = _Landed()
    async with aclosing(_empty_the_warehouse(delete, ns_conn, context=context)) as emptying:
        async for step in emptying:
            so_far = so_far.added(step.landed)
            yield step
    # The row goes last, since the request is sent again by its id to finish a delete that failed. The grants go in the same
    # transaction, so that none a create writes meanwhile outlives the delete.
    revoked = 0
    owed: OwedEvent | None = None
    try:
        async with delete.database.writing() as session, waiting_at_most(session, what=f"warehouse {delete.warehouse_id!r}"):
            if not await warehouses.hold_for_ending(session, delete.warehouse_id, delete.run.attempt):
                raise delete.run.taken_over()
            await _require_nothing_dropped_since_the_plan(session, delete)
            await _require_no_table_left(session, delete)
            await delete.run.require_running_in(session)
            revoked = await object_grants.revoke_removed_object(context, fga_ids.warehouse_object(delete.warehouse_id))
            await (warehouses.remove if delete.purge_bucket else warehouses.mark_deleted)(session, delete.warehouse_id, delete.run.attempt)
            await declaration.forget_grants_on(session, fga_ids.warehouse_object(delete.warehouse_id))
            owed = await owe(session, so_far)
    except Exception:
        # The grants are gone although the transaction failed, so the answer counts them.
        if revoked:
            yield _Step(landed=_Landed(revoked=revoked))
        raise
    yield _Step(landed=_Landed(revoked=revoked), owed=owed)


async def _require_nothing_dropped_since_the_plan(session: AsyncSession, delete: _WarehouseDelete) -> None:
    """Refuse to end the warehouse when something of it was dropped while the delete ran.

    Its trash entry would outlive the warehouse, and its data would never be deleted. The answer is final only in the
    transaction that ends the warehouse's row, with the row held.

    Raises:
        BytesAwaitingPurgeError: The delete keeps the bucket, and data of a dropped table is still to be deleted.
        ConcurrentModificationError: Something was dropped. The request sent again removes it with the rest.
    """
    dropped = await warehouses.trash_owned_by(session, delete.warehouse_id)
    if not delete.purge_bucket and not delete.bucket_missing:
        _require_no_bytes_awaiting_the_purge(delete.warehouse_id, dropped, status=delete.status)
    if dropped:
        raise ConcurrentModificationError(f"{len(dropped)} object(s) of warehouse {delete.warehouse_id!r} were dropped while it was deleted; retry")


async def _require_no_table_left(session: AsyncSession, delete: _WarehouseDelete) -> None:
    """Refuse to end the warehouse while a table in it still has its row, which nothing would find afterwards.

    A table that owes a step does not count: the catalog's timer ends it once its warehouse is deleted. Neither do the
    tables of a warehouse in another store, whose delete takes only the record.

    Raises:
        ConcurrentModificationError: A table came or changed while the delete ran. The request sent again removes it.
    """
    if delete.in_estate_store and (left := await table_rows.standing_beneath(session, delete.warehouse_id)):
        raise ConcurrentModificationError(f"{len(left)} table(s) of warehouse {delete.warehouse_id!r} changed while it was deleted; retry")


async def _empty_the_warehouse(delete: _WarehouseDelete, ns_conn: LanceNamespace | None, *, context: AuthzContext) -> AsyncGenerator[_Step]:
    """Remove the trash, the namespaces and tables, and the bucket when asked, yielding each step as it lands.

    `require_running` comes before every change. A request that lost the delete to another must not touch a warehouse that
    was created again since.
    """
    for entry in delete.trashed:
        async with aclosing(_end_trashed(entry, delete, context=context)) as ending:
            async for step in ending:
                yield step
    for table in delete.lost:
        # Its grants stay until the walks below, which find it by them.
        await delete.run.require_running()
        await warehouse_removal.end_lost_table(
            context.settings, delete.database, table, purge=delete.purge_bucket, forget=delete.purge_bucket or delete.bucket_missing, force=delete.force
        )
        yield _Step(landed=_Landed(tables_removed=[table.name]), detached=(tuple(table.segments), table.uuid))
    if ns_conn is not None:
        async with aclosing(_remove_every_subtree(delete, ns_conn, context=context)) as removing:
            async for step in removing:
                yield step
        # Asked again when the row ends. Asked here too, so that the refusal comes while the warehouse is still whole.
        async with delete.database.reading() as session:
            await _require_nothing_dropped_since_the_plan(session, delete)
        await delete.run.require_running()
        yield _Step(landed=_Landed(entry_removed=await _drop_its_own_entry(delete, ns_conn)))
    # A namespace that an earlier attempt removed is found only through its link to this warehouse, which goes with the
    # warehouse's own grants.
    ended = {fga_ids.namespace_object(subtree.uuid) for subtree in delete.subtrees if subtree.uuid is not None}
    for orphan in await object_grants.orphaned_children(context, delete.database, fga_ids.warehouse_object(delete.warehouse_id), ended=ended):
        async with aclosing(_end_subtree_grants(delete, context=context, root_uuid=orphan, removed=[])) as ending:
            async for step in ending:
                yield step

    if delete.lost:
        # The namespaces' walks above ended the tables their edges name, and so keep a table findable until its grants are
        # gone. This ends what is left: a table no edge names, and every table's records when authorization is off.
        removed = [GovernedObject(kind="table", segments=table.segments, uuid=table.uuid) for table in delete.lost]
        async with aclosing(_end_subtree_grants(delete, context=context, root_uuid=None, removed=removed)) as ending:
            async for step in ending:
                yield step
        # The index does not name a lost namespace, so those that are told are the ones the lost tables were named in.
        names = {fga_ids.canonical_object_id(table.segments[:depth]) for table in delete.lost for depth in range(2, len(table.segments))}
        names -= {fga_ids.canonical_object_id(namespace) for subtree in delete.subtrees for namespace in subtree.namespaces}
        yield _Step(landed=_Landed(namespaces_dropped=sorted(names, key=lambda name: (-name.count(CATALOG_DELIMITER), name))))

    # A bucket made since under the missing one's name is not this warehouse's to empty.
    if delete.purge_bucket and not delete.bucket_missing:
        still_running = partial(from_thread.run, delete.run.require_running)
        purged = await run_in_threadpool(partial(warehouses.purge_bucket, delete.bucket, delete.so, before_each_delete=still_running))
        yield _Step(landed=_Landed(purged=purged, bucket_purged=True))


async def _drop_its_own_entry(delete: _WarehouseDelete, ns_conn: LanceNamespace) -> bool:
    """Remove the warehouse's own entry from its index. `False` when an earlier attempt did.

    Raises:
        ContainerHoldsError: The index still holds tables, named in `holds`. The plan lists tables by their namespaces, so it
            misses one whose namespace is gone.
        NamespaceNotEmptyError: The index holds something else.
    """
    try:
        await run_in_threadpool(native.call, ns_conn, "drop_namespace", DropNamespaceRequest(id=[delete.warehouse_id]))
    except NamespaceNotFoundError:
        return False
    except NamespaceNotEmptyError as exc:
        async with delete.database.reading() as session:
            tables = [table.name for table in await table_rows.standing_beneath(session, delete.warehouse_id)]
        if not tables:
            raise
        raise hierarchy.ContainerHoldsError(
            f"warehouse {delete.warehouse_id!r} still holds {len(tables)} table(s): {', '.join(tables)}. Drop them, then delete it again",
            holds=tables,
        ) from exc
    return True


async def _remove_every_subtree(delete: _WarehouseDelete, ns_conn: LanceNamespace, *, context: AuthzContext) -> AsyncGenerator[_Step]:
    """Remove the warehouse's namespaces one after another with everything in them, yielding each step."""
    for subtree in delete.subtrees:
        async with aclosing(_remove_subtree(subtree, delete, ns_conn, context=context)) as removing:
            async for step in removing:
                yield step


async def _end_trashed(entry: TrashRecord, delete: _WarehouseDelete, *, context: AuthzContext) -> AsyncGenerator[_Step]:
    """End one object in the trash, its grants first, yielding each step as it lands."""
    kind, canonical = str(entry.kind or "table"), entry.id
    trashed_uuid = entry.uuid
    if trashed_uuid is not None:
        obj = fga_ids.object_of(kind, trashed_uuid)
        await delete.run.require_running()
        yield _Step(landed=_Landed(revoked=await object_grants.revoke_removed_object(context, obj)))
    else:
        log.warning("warehouse_cascade_trash_uuid_unread", extra={"warehouse": delete.warehouse_id, "kind": kind, "id": canonical})
    await delete.run.require_running()
    await warehouse_removal.forget_trashed(context.settings, delete.database, entry, purge=delete.purge_bucket, bucket_missing=delete.bucket_missing)
    yield _Step(landed=_Landed(trash_ended=[f"{kind}:{canonical}"]))


async def _remove_subtree(
    subtree: warehouse_removal.NamespaceSubtree, delete: _WarehouseDelete, ns_conn: LanceNamespace, *, context: AuthzContext
) -> AsyncGenerator[_Step]:
    """Remove one namespace of the warehouse with everything in it, yielding each step as it lands."""
    # A listed table that left before its turn is not added, so its records and grants stay.
    removed = [item for item in subtree.descendants if item.kind == "namespace"]
    for item in subtree.descendants:
        if item.kind != "table":
            continue
        await delete.run.require_running()
        if await warehouse_removal.detach_table(
            ns_conn, context.settings, delete.database, segments=item.segments, purge=delete.purge_bucket, force=delete.force, table_uuid=item.uuid
        ):
            removed.append(item)
            yield _Step(landed=_Landed(tables_removed=[fga_ids.canonical_object_id(item.segments)]), detached=(tuple(item.segments), item.uuid))
    for unidentified in subtree.unidentified:
        await delete.run.require_running()
        if await namespace_subtrees.detach_unidentified_table(
            ns_conn, context.settings, delete.database, table=unidentified, forget_base_record=delete.purge_bucket
        ):
            yield _Step(landed=_Landed(tables_removed=[fga_ids.canonical_object_id(unidentified.segments)]), detached=(tuple(unidentified.segments), None))
    for namespace in subtree.namespaces:
        await delete.run.require_running()
        try:
            await run_in_threadpool(native.call, ns_conn, "drop_namespace", DropNamespaceRequest(id=namespace))
        except NamespaceNotFoundError:
            # It went before its turn. Refusing here would leave records and grants that nobody can end.
            log.warning("warehouse_cascade_namespace_absent", extra={"warehouse": delete.warehouse_id, "namespace": namespace})
        yield _Step(landed=_Landed(namespaces_dropped=[fga_ids.canonical_object_id(namespace)]))
    async with aclosing(_end_subtree_grants(delete, context=context, root_uuid=subtree.uuid, removed=removed)) as ending:
        async for step in ending:
            yield step


async def _end_subtree_grants(
    delete: _WarehouseDelete, *, context: AuthzContext, root_uuid: str | None, removed: list[GovernedObject]
) -> AsyncGenerator[_Step]:
    """End the records and grants of everything removed with a namespace, yielding each step as it lands."""
    await delete.run.require_running()
    async with aclosing(object_grants.end_removed_subtree(context, database=delete.database, root_uuid=root_uuid, removed=removed)) as ending:
        async for count in ending:
            yield _Step(landed=_Landed(revoked=count))
            await delete.run.require_running()


def _partially_deleted(landed: _Landed, delete: _WarehouseDelete, failure: Exception) -> PartiallyAppliedError:
    """Log a delete that failed half way, and build the 503 that lists what was removed."""
    log.error(
        "warehouse_delete_partial",
        extra={
            "warehouse": delete.warehouse_id,
            "project": delete.project,
            "bucket": delete.bucket,
            "namespaces_dropped": landed.namespaces_dropped,
            "tables_removed": landed.tables_removed,
            "trash_ended": landed.trash_ended,
            "tuples_revoked": landed.revoked,
            "bucket_purged": landed.bucket_purged,
        },
        exc_info=failure,
    )
    # What landed goes in `extensions`, since the message of a 5xx is not shown to the caller.
    return PartiallyAppliedError(
        f"warehouse {delete.warehouse_id!r} was PARTIALLY deleted: {len(landed.namespaces_dropped)} namespace(s) dropped, "
        f"{len(landed.tables_removed)} table(s) removed, {len(landed.trash_ended)} trashed object(s) ended and {landed.revoked} tuple(s) "
        "revoked before the failure. Every step is "
        "idempotent — re-issue this call to finish it.",
        extensions={
            "warehouse": delete.warehouse_id,
            "namespaces_dropped": landed.namespaces_dropped,
            "tables_removed": landed.tables_removed,
            "trash_ended": landed.trash_ended,
            "tuples_revoked": landed.revoked,
            "bucket_purged": landed.bucket_purged,
            "partial": True,
        },
    )


@management_router.post("/{warehouse_id}/validate", response_model_exclude_none=True)
async def validate_warehouse_credentials(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    vendor: VendorDep,
) -> ProbeReport:
    """Test that a warehouse's object store confines the credentials issued for it.

    Requires `can_create_warehouse` on its project. The test issues credentials for a new path under `_validate/` in the
    bucket, writes and reads there, and tries what the store must refuse: writing outside the path, writing an object a
    second time when the write says it must be new, and, with a writer's credentials, writing a final manifest or a tag or
    branch. What it wrote is removed. Every check is reported, also after one failed, and the answer is 200 either way:
    read `outcome`. `enforced` is left out when the store could not be asked.

    Refused with 404 when the warehouse does not exist or the caller lacks the permission, and with 406 when it is in
    another object store than the catalog's.
    """
    async with database.reading() as session:
        record = await warehouse_records.get_warehouse(session, warehouse_id)
    if record is None:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
    try:
        await door_gates.require_can_create_warehouse(context, project=record.project)
    except PermissionDeniedError as exc:
        raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}") from exc
    # The test always reaches the estate's store, so it would say nothing about another.
    require_estate_store(record.endpoint, estate=context.settings.s3_endpoint, subject=f"warehouse {warehouse_id!r}")

    subject = caller_subject(context.token)
    probe = partial(
        storage_probe.run_scope_probe, record.root_uri, vendor=vendor, store_endpoint=context.settings.s3_endpoint, session_name=role_session_name(subject)
    )
    checks = await run_in_threadpool(probe)
    return summarize_probe(checks)
