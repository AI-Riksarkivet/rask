"""How a dataset that already exists enters the catalog, and how a table's location is taken back at an undrop: the
registration's admission against its row and its base record, its convergence when made again, and its undoing.

A registration's row claims the location before its first ``__manifest`` call, owing the registration to the door, and
records on the row when the dataset is admitted; the door settles it once the table is announced. A door that stops
leaves it to the catalog, which completes a registration that was admitted and whose name resolves to the location, and
otherwise undoes it: the name detached, what the admission took released, the grants taken back and the row ended.

The door authorizes the caller, seeds and takes back grants and files what it announces; nothing here reads a request
or a grant.
"""

import logging
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    DescribeTableRequest,
    InternalError,
    InvalidInputError,
    InvalidTableStateError,
    LanceNamespace,
    RegisterTableRequest,
    UnsupportedOperationError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.core import native, provenance_guard
from catalog.core.config import Settings
from catalog.core.formats import refuse_properties_kept_nowhere, reject_unsupported_properties
from catalog.core.modes import RegisterMode
from catalog.core.namespace import RegisteredDataset, registered_dataset_facts
from catalog.services import clone_endings, commit_reconcile, commit_rows, object_endings, table_bases, table_claims
from catalog.services import table_rows as table_rows_catalog
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.process.supervision import is_fault
from lakehouse.records import base_registry, table_rows, trash
from lakehouse.records.table_rows import claimed_path
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def registration_points_at(registered: str, claimed: str) -> bool:
    """Whether an existing ABSOLUTE registration is the location a register body CLAIMS.

    The claim is relative (`8f3a_ns$t` or `t.lance`), the registration absolute
    (`s3://bucket/8f3a_ns$t`), so this asks whether the claim is the registration's TAIL on a path
    BOUNDARY. A bare `endswith` would accept `ns$t` against `s3://b/other_ns$t`, which is a different
    table — and the whole point of the check is that a 409 at a different location is a genuine id
    conflict this must not converge.
    """
    left, right = registered.rstrip("/"), claimed.rstrip("/")
    return left == right or left.endswith("/" + right)


def absolute_table_location(ns: LanceNamespace, segments: list[str], registered: str | None) -> str | None:
    """The table's ABSOLUTE location, falling back to what the register returned.

    `register_table` ECHOES the caller's own path: measured 2026-09-11 on a `dir` namespace, registering
    `location="t.lance"` answers `response.location == 't.lance'` while `describe_table` on the same
    table answers `/<root>/t.lance`. Emitting the echo puts a relative URI on the CREATED edge and on the
    control event's `location` extra.

    WHAT THAT COSTS IS A LOCATION NO READER CAN OPEN: the `source_uri` rides the event into the feed
    and on to a forwarded graph backend as the dataset's dataSource, and a relative path there names
    nothing outside the caller's own working directory. Nothing re-runs to correct it, because the feed
    keeps the event it was given.

    THE BACKEND RESOLVES IT AGAINST THE RIGHT ROOT, which is why this asks rather than joining against a
    configured one: a table belongs to its warehouse's root, and a caller-side join would
    be wrong for exactly the tenant tables that matter.

    NEVER FAILS THE REGISTER. The registration is already committed, so an unreachable describe or an
    empty answer leaves the registered value — no worse than before, where raising would turn a
    successful register into a 500 the caller cannot retry into a better state. Neither caller judges
    with it: the 409 branch compares the resolved location against the body's, and a fresh registration
    keys its location claim by it ([[LH-204]]).
    """
    try:
        described = native.call(ns, "describe_table", DescribeTableRequest(id=segments))
    except BaseException as exc:  # noqa: BLE001 — any failure degrades to the registered value, never to a 500, a native panic too
        if not is_fault(exc):
            raise
        log.warning("register_location_unresolved", extra={"table": segments, "error": str(exc)})
        return registered
    return getattr(described, "location", None) or registered


class Registration(BaseModel):
    """What every step of one registration shares: the table it registers, the uuid it minted, and the store and the
    database it is in."""

    # `arbitrary_types_allowed` for `ns` and `database`: neither a LanceNamespace nor a pool is a pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    id: str
    segments: list[str]
    canonical: str
    table_uuid: str
    #: The location as the caller named it, relative to the namespace root.
    relative: str
    # A namespace connection is opaque: what the door was handed is what it uses, a stand-in in a test included.
    ns: SkipValidation[LanceNamespace]
    settings: Settings
    so: StorageOptions
    database: SkipValidation[Database]
    claims: table_claims.TableClaims
    context: table_bases.RegistrationContext

    @property
    def location(self) -> str:
        """Where the backend holds the registered table, spelled as the store opens it: the namespace root and the
        location the caller named, joined literally. A ``%`` there is part of a directory's name, which the backend keeps
        re-encoded: measured on pylance 15.0.0, a table registered at ``a%41`` is described at ``<root>/a%2541``."""
        root = self.context.root
        return key_uri(store_of(root), f"{claimed_path(root)}/{self.relative}")


#: What a registration records beside its step once its dataset is admitted: the catalog completes only such a one.
ADMITTED: Final = "admitted"


class AdmissionKeptError(Exception):
    """A registration failed after its admission, and what the admission took could not all be released: its row keeps
    the location, as at every end of a clone whose tag the store keeps, and the step is left to the catalog, whose undo
    releases the rest and ends the row."""

    def __init__(self, failure: Exception) -> None:
        super().__init__(f"the registration failed ({failure}) and what its admission took could not all be released")
        #: What stopped the registration, which its door answers.
        self.failure = failure


class Admission(BaseModel):
    """What admitting a registered dataset decided: the registration its row owes, where it resolves, and what it took."""

    model_config = ConfigDict(frozen=True)

    owed: table_claims.Marked
    location: str
    admitted: table_bases.Admitted


def refuse_an_unservable_registration(body: RegisterTableRequest) -> None:
    """Refuse a registration the register door does not serve, from the request alone."""
    # `mode` WAS ACCEPTED AND NEVER READ. The generated model states two: "Create (default): the
    # operation fails with 409. Overwrite: the existing table registration is replaced with the new
    # registration." This door passes `body` straight to the backend, and the backend ignores the
    # field — measured 2026-09-13 on the namespace twin, where every mode raised the same conflict —
    # so a caller asking to REPLACE a registration got the 409 that means "it already exists".
    #
    # Replacing a registration is not implemented here, and refusing says which of the two it is. It
    # is also not a cosmetic difference: `register_table` ATTACHES bytes the catalog does not own, so
    # silently treating "replace" as "conflict" leaves the caller believing their new location was
    # rejected as a duplicate rather than never attempted.
    #
    # A value outside those two is refused by the parse itself, as InvalidInput naming it — `ExistOk`
    # included, which the spec gives `create` and not the register door (`RegisterMode`).
    #
    # Declined as the spec's Unsupported (406, code 0), which RegisterTable lists: the mode is well formed, and this
    # catalog does not serve it.
    if RegisterMode.parse(body.mode) is RegisterMode.OVERWRITE:
        raise UnsupportedOperationError(
            "mode 'Overwrite' is not supported on this door: replacing a registration would detach bytes this "
            "catalog does not own from the table that currently points at them. Deregister the existing table "
            "first, then register the new location."
        )
    # LANCE-ONLY (2026-08-15 ruling), the platform's keys and every other property, as at `declare_table`.
    reject_unsupported_properties(body.properties)
    provenance_guard.refuse_reserved_keys(body.properties or {}, door="register properties")
    refuse_properties_kept_nowhere(body.properties, door="register")


async def converge_a_registration_made_again(registration: Registration) -> None:
    """Write the base record of a table registered again where it stands, when its dataset is judged clean; else nothing."""
    # THE TABLE'S BASE RECORD STILL CONVERGES, AND ONLY WHEN THE LOCATION MATCHES. A 409 at a different location is a
    # genuine id conflict, a different table living there. Same location means this IS that table, so its record is the
    # one a fresh registration would have written. Its caller answers the 409 either way.
    registered = await run_in_threadpool(absolute_table_location, registration.ns, registration.segments, None)
    # THE CLAIM IS CHECKED AS THE TAIL OF THE REGISTRATION, not by equality. The body carries a RELATIVE location — the
    # dir backend refuses an absolute one on the register door — while the registered one is absolute. Resolving both through
    # `absolute_table_location` would be dead code that looks live: it PREFERS the described location over its argument,
    # so both sides come back identical and the guard would admit every 409 regardless of where it pointed.
    claimed = (registration.relative or "").strip("/")
    if not (registered and claimed and registration_points_at(registered, claimed)):
        return
    # A refused register whose detach failed also lands here on retry; a flag-256 dataset's
    # record is never converged, and a dataset that cannot be read is not judged clean.
    try:
        facts = await run_in_threadpool(registered_dataset_facts, registered, registration.so)
    except Exception as exc:
        log.warning("register_converge_unjudged", extra={"table": registration.id, "location": registered, "error": str(exc)[:300]})
        raise
    if facts is None:
        return
    if facts.mixed:
        log.warning("register_converge_refused_mixed_file_versions", extra={"table": registration.id, "location": registered})
        return
    if not facts.stable_row_ids:
        log.warning("register_converge_refused_unstable_row_ids", extra={"table": registration.id, "location": registered})
        return
    await _converge_the_base_record(registration, registered, facts)


async def _converge_the_base_record(registration: Registration, registered: str, facts: RegisteredDataset) -> None:
    """Record the bases of the dataset at ``registered`` and claim its data directories, or log why it records nothing."""
    # THE RECORD CONVERGES ([[LH-279]]). A writer that registers its output on every run re-enters
    # the register door each time, so a table registered before its record existed gets one here — judged
    # exactly as a fresh registration's bases are, and never for a base nothing sanctions.
    #
    # A registered clone's roots stand on the pins its record holds, which its tags keep, and only a registration
    # takes those tags (`table_bases.admit_registered_table`): a record naming a source whose version nothing
    # keeps is never written ([[LH-576]]). A clone left attached without its record is deregistered and
    # registered again.
    clone = await run_in_threadpool(partial(table_bases.clone_of, facts.clone, facts.bases, location=registered, context=registration.context))
    if clone.sources:
        log.warning("register_converge_refused_clone", extra={"table": registration.id, "location": registered})
        return
    unsanctioned = False
    entries: list[base_registry.RecordedBase] = []
    try:
        entries = await run_in_threadpool(
            partial(
                table_bases.entries_for_registration,
                registered,
                facts.bases,
                database=registration.context.database,
                configured=registration.context.configured,
                data_allowlist=registration.context.data_allowlist,
                clone=clone,
            )
        )
    except InvalidInputError:
        unsanctioned = True
    if unsanctioned:
        log.warning("register_converge_refused_unrecorded_bases", extra={"table": registration.id, "location": registered})
        return
    # [[LH-252]] A data directory another table holds is never converged into this one's record, and one is
    # claimed only for the uuid the location's row records ([[LH-575]]).
    async with registration.database.reading() as session:
        standing = await table_rows.at_path(session, location=registered)
    if standing is None:
        log.warning("register_converge_refused_unidentified", extra={"table": registration.id, "location": registered})
        return
    held = False
    try:
        await run_in_threadpool(partial(table_bases.claim_registered_directories, registration.context, entries, table_uuid=standing.uuid))
    except InvalidInputError:
        held = True
    if held:
        return
    await run_in_threadpool(base_registry.claim_bases, registration.context.database, registered, entries)
    log.info("register_converged_base_record", extra={"table": registration.id, "location": registered})


async def deregister(registration: Registration) -> None:
    """Deregister the table this registration attached, leaving its bytes where they were found."""
    # DEREGISTER, never drop. Register ATTACHES bytes that already existed and are not ours to
    # destroy — the whole point of the door. Deregister is the exact inverse: it removes the
    # catalog object this request created and leaves the data exactly where it was found.
    await run_in_threadpool(native.call, registration.ns, "deregister_table", DeregisterTableRequest(id=registration.segments))


async def release_the_location(registration: Registration, owed: table_claims.Marked | None) -> None:
    """End the row this registration claimed, and the records kept under its uuid."""
    # Only the row this registration claimed, under the uuid it minted: a claim refused took none, and the row standing
    # there is another table's.
    if owed is not None:
        await run_in_threadpool(table_claims.end, registration.database, owed)
    await object_endings.end_what_it_keeps(registration.settings, registration.database, "table", uuid=registration.table_uuid)


async def detach_the_registration(registration: Registration, owed: table_claims.Marked | None) -> None:
    """Deregister the table and end the row its registration claimed, where it claimed one."""
    await deregister(registration)
    await release_the_location(registration, owed)


async def require_registered_where_claimed(registration: Registration, owed: table_claims.Marked) -> str:
    """The location the backend describes the registered table at, which is the one its row claimed; the row's where the
    backend does not describe it, since the registration landed and only the read after it failed.

    Raises:
        InternalError: The backend resolved the location elsewhere than the row claims.
    """
    described = await run_in_threadpool(absolute_table_location, registration.ns, registration.segments, None)
    if described is None:
        return registration.location
    if claimed_path(described) != owed.row.path:
        log.error("register_resolved_elsewhere", extra={"table": registration.id, "claimed": owed.row.path, "described": claimed_path(described)})
        raise InternalError(f"the backend resolved {registration.id} at another location than the one its row claimed")
    return described


async def claim_the_location(registration: Registration) -> table_claims.Marked:
    """Claim the location the backend will hold the table at for the registration's row, its commit marks at each ref's
    head written with it.

    Raises:
        InvalidInputError: Another table's row holds the location, one containing it, or one beneath it.
        ConcurrentModificationError: Another claim held an overlapping location past the wait, or a clone's ending
            stands at the location.
    """
    # The commit marks at each ref's head ([[LH-550]]), read before and written in the row's own transaction: every
    # version the dataset holds now was committed past every door, and the row is what makes the table one the commit
    # reconciler reads, so no pass reads it without its marks.
    heads = await run_in_threadpool(commit_reconcile.registered_heads, registration.location, registration.so)
    # The row ([[LH-204]]): a table that holds the location, a trashed one included, or one a rename is moving, refuses
    # this registration even when the manifest shows no other row at the location.
    try:
        owed = await run_in_threadpool(
            partial(
                table_claims.claim,
                registration.database,
                registration.location,
                table_uuid=registration.table_uuid,
                table=registration.canonical,
                laid_out=False,
                step="register",
                then=partial(commit_rows.raise_marks, table_uuid=registration.table_uuid, refs=heads),
            )
        )
    except table_rows_catalog.LocationHeldError as held:
        log.warning("register_refused_held_location", extra={"table": registration.id, "location": held.path, "holder": held.holder})
        raise table_bases.occupied_location_refusal(registration.relative) from None
    # Holding the location, so of this registration and the finish of an ending there, the second sees the first (ADR
    # 0198 §1): the clone that ended here may hold tags of the very names this one would take.
    try:
        await run_in_threadpool(clone_endings.refuse_registration_while_ending, registration.database, registration.location)
    except Exception:
        await run_in_threadpool(table_claims.end, registration.database, owed)
        raise
    return owed


async def admit_the_registration(registration: Registration, owed: table_claims.Marked, asked: set[str]) -> Admission:
    """Judge the registered dataset its row now holds the location for, and admit it."""
    verdict = await run_in_threadpool(
        table_bases.judge_registered_table,
        registration.ns,
        registration.so,
        registration.segments,
        context=registration.context,
    )
    # The sources judged on the registered dataset are the ones its caller was asked for: one that differs (the source
    # changed hands meanwhile) was asked of no one, and is refused as one the caller may not tag.
    if unasked := [source for source in verdict.sources if source.table_uuid not in asked]:
        log.warning("register_refused_unasked_clone_source", extra={"table": registration.id, "sources": [source.table for source in unasked]})
        raise table_bases.refused_clone(unasked[0].location)
    admitted = await run_in_threadpool(
        partial(table_bases.admit_registered_table, registration.so, verdict=verdict, clone_uuid=registration.table_uuid, context=registration.context)
    )
    return Admission(owed=owed, location=verdict.location, admitted=admitted)


async def record_the_admission(registration: Registration, admission: Admission) -> None:
    """Record on the row that the registration's dataset was admitted, once what it announces is filed: a registration
    the catalog completes was admitted in full and filed, and one it finds unrecorded it undoes.

    Raises:
        ConcurrentModificationError: The catalog settled the registration meanwhile; what the admission took is released.
        AdmissionKeptError: The record failed and what the admission took could not all be released.
    """
    owed = admission.owed
    try:
        recorded = await run_in_threadpool(table_claims.record, registration.database, owed, {ADMITTED: True})
    except Exception as failure:
        await _release_or_leave(registration, admission, failure)
        raise
    if not recorded:
        log.error("register_settled_by_the_catalog", extra={"table": registration.id})
        settled = ConcurrentModificationError(f"the registration of {registration.id} was settled by the catalog while it was being admitted")
        await _release_or_leave(registration, admission, settled)
        raise settled


async def _release_the_admission(registration: Registration, admission: Admission) -> None:
    await run_in_threadpool(
        partial(table_bases.release_admitted, admission.admitted, clone_location=admission.location, so=registration.so, context=registration.context)
    )


async def _release_or_leave(registration: Registration, admission: Admission, failure: Exception) -> None:
    """Release what ``admission`` took, for a registration ``failure`` stopped; where that fails, leave its step to the
    catalog at once.

    Raises:
        AdmissionKeptError: A release failed.
    """
    try:
        await _release_the_admission(registration, admission)
    except Exception as kept:
        log.error("register_admission_kept", extra={"table": registration.id, "error": f"{type(kept).__name__}: {kept}"[:300]})
        await run_in_threadpool(table_claims.leave_to_the_catalog, registration.database, admission.owed)
        raise AdmissionKeptError(failure) from kept


async def settle_the_registration(registration: Registration, admission: Admission) -> None:
    """Clear the registration the admitted table's row owes, the door done with it. Logged, never raised: the catalog
    completes a registration left owed that was admitted and whose name resolves to the location."""
    try:
        settled = await run_in_threadpool(table_claims.settle, registration.database, admission.owed)
    except Exception as exc:  # noqa: BLE001 — the table is registered, owned and announced
        log.warning("register_left_owed", extra={"table": registration.id, "error": str(exc)[:300]})
        return
    if not settled:
        # Only the catalog settles a registration its door owes, once the request outran its lease: it found this one
        # admitted, so it completed it as this door would have.
        log.warning("register_settled_by_the_catalog", extra={"table": registration.id})


async def undo_the_admitted_registration(registration: Registration, admission: Admission) -> None:
    """Deregister the admitted table, release what its admission took, then end its row."""
    # The ``__manifest`` row first: while the table is attached its record must stay, because its manifest still
    # declares those bases. Then the entries, directories and clone tags this registration took, and the table's row last,
    # as at every other end of a clone: a tag the store keeps leaves the location held, so no clone registered
    # there next takes a tag of the same name while this one stands.
    await deregister(registration)
    await _release_the_admission(registration, admission)
    await release_the_location(registration, admission.owed)


class DropToRestore(BaseModel):
    """The trash record an undrop restores, and the uuid it keeps."""

    model_config = ConfigDict(frozen=True)

    record: trash.TrashRecord
    uuid: str
    #: The uuid of the table registered under the name now, where one is.
    standing: str | None = None


async def take_the_location_back(database: Database, *, location: str, canonical: str, record_uuid: str) -> None:
    """Refuse an undrop of the table ``record_uuid`` unless its own row still holds ``location``.

    The drop kept the table's row ([[LH-204]]), so the location is still this table's; another row there means another
    table now resolves to these bytes, and re-attaching this id would put two live ids on one dataset.

    Raises:
        InvalidTableStateError: Another table's row holds the location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        held = await table_rows.at_path(session, location=location)
    if held is not None and held.uuid != record_uuid:
        log.warning("undrop_refused_held_location", extra={"table": canonical, "location": location, "holder": held.name})
        raise InvalidTableStateError(f"cannot undrop {canonical}: its location is now held by another table")
