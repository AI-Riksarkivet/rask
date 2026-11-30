"""The shared read-back-and-emit trailer for catalog mutations that record versioned lineage.

Every endpoint whose native op commits a table change ends the same way: read the produced version +
per-version schema off the dataset, then publish a best-effort write event. One helper (instead of a
copy per endpoint module) so the two correctness properties live in exactly one place:

* **the commit, never a re-read** — the version is the one the write itself reported (a handle's
  version after the commit, a response's ``version``, or the version its ``transaction_id`` committed),
  and the schema comes from ONE open pinned to it, at the location the write committed at, so neither a
  concurrent writer nor a table created under the name since can lend its version or its schema to this
  event's output;
* **best-effort throughout** — the mutation is already committed when this runs, so a read-back failure
  degrades the lineage enrichment (versionless / schemaless emit) but never fails the request.

Ops that emit a versionless marker with no read-back (drop/deregister/declare/register) call
``emit_write_event`` directly.
"""

from collections.abc import Mapping
from uuid import UUID

from fastapi.concurrency import run_in_threadpool

from catalog.api.authz import write_doors
from catalog.api.dependencies import Resolver
from catalog.api.security import Caller
from catalog.core import run_context, version_retention
from catalog.core.base_judge import BaseJudge
from catalog.core.config import CatalogStore
from catalog.core.lineage_emit import LineageEmitter, UuidReader, emit_write_event, run_inputs
from catalog.core.run_context import RunContext, RunInput
from catalog.services import provenance, table_inputs
from catalog.services.table_claims import DoorTable
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.storage.options import StorageOptions


def door_stamp(token: Caller | None, operation: str, run: RunContext | None = None) -> dict[str, str]:
    """The transaction properties a door stamps on the commit it makes ([[LH-497]]): the verified caller, the lineage
    ``operation`` it is announced as, and the run when the request names one (:func:`run_context.commit_properties`)."""
    return run_context.commit_properties(run, author=token.subject if token is not None else None, operation=operation)


async def seen_inputs(resolver: Resolver, declared: Mapping[str, RunInput]) -> list[provenance.SeenTable]:
    """The inputs ``declared`` (uuid to input, :func:`write_doors.declared_inputs`) as provenance names them: the uuid the
    write judge authorized each as, the name it was declared by, and where it lives, from the request's one resolution."""
    seen: list[provenance.SeenTable] = []
    for input_uuid, entry in declared.items():
        resolved = await resolver.table(list(entry.table))
        location = resolved.claim.claim.location if resolved.claim is not None else resolved.location
        seen.append(provenance.SeenTable(uuid=UUID(input_uuid), name=fga_ids.canonical_object_id(entry.table), location=location))
    return seen


async def declare_inputs(
    settings: CatalogStore, *, database: Database, resolver: Resolver, run: RunContext | None, table: DoorTable, segments: list[str]
) -> None:
    """Record, before a door commits to ``table``, each input ``run`` declares, by the uuid the write judge authorized it
    as, in the catalog's input record (:mod:`catalog.services.table_inputs`, [[LH-541]]), and have the door's pending entry
    declare them as provenance just before it is filed (:meth:`DoorTable.declares`, ADR 0231); nothing for a run declaring
    none.

    Raises:
        InvalidInputError: A declared input names no table.
        UnidentifiedObjectError: The run declares an input and the table records no uuid to keep it under.
        InternalError: The table's input record does not read as one, or kept changing under every write.
        OSError: The store refused the record's read or write.
    """
    declared = await write_doors.declared_inputs(resolver, run)
    hook = table_inputs.recorder(settings.registry_root, settings.storage_options(), name=fga_ids.canonical_object_id(segments), declared=declared)
    if hook is None:
        return
    await run_in_threadpool(hook, table.resolved.require_uuid())
    table.declares(provenance.Declaration(database, inputs=await seen_inputs(resolver, declared)))


async def emit_measured_write(
    emitter: LineageEmitter,
    segments: list[str],
    *,
    location: str,
    judge: BaseJudge,
    so: StorageOptions,
    token: Caller | None,
    operation: str,
    pin_version: int | None,
    branch: str | None,
    uuids: UuidReader,
    run: RunContext | None = None,
    commits_rows: bool = False,
) -> None:
    """Read back ``(version, schema)`` in one pinned open, whose bases ``judge`` judges (the door's table's), then emit the
    best-effort write event.

    ``pin_version`` is the version the write COMMITTED. REQUIRED, with no default, so every door states
    which commit it made: a reopen cannot answer that, because under concurrent writes the latest snapshot
    is another writer's commit. A door whose response names no version resolves one with
    ``tables.versions.committed_version`` from its ``transaction_id``; ``None`` means the commit could not be
    identified, and the event is versionless.

    ``branch`` is the ref the write COMMITTED TO (``None`` = main), required for the same reason: a branch
    has its own version sequence and its own schema, so a door that leaves it out records a branch write
    as a write to main. A branch write also carries that branch's ``branch_identifier``, because a recreated
    branch restarts its numbering and ``(ref, version)`` alone then names two commits.

    ``run`` is the run the writer named (:mod:`catalog.core.run_context`): its inputs become the event's
    version-pinned inputs, the derivation edge the catalog records for the write, and its id and job ride the
    event.

    ``commits_rows`` says the commit added rows, which makes a table's first version a write rather than a
    dataset change ([[LH-492]]).

    ``location`` is where the write committed: the location its door resolved ([[LH-530]]), or the one a create made.

    ``uuids`` reads the table's uuid from the claim at the location the read-back opened, the table the write landed in.
    """
    # A request may spell main by name; the event records main as no ref at all, as Lance does.
    ref = version_retention.recorded_branch(branch)
    readback = await run_in_threadpool(versions.read_version_and_schema, location, so, segments, judge=judge, pin_version=pin_version, branch=ref)
    identifier = await run_in_threadpool(versions.branch_identifier, location, so, segments, branch=ref) if ref is not None else None
    await emit_write_event(
        emitter,
        segments,
        author=token.subject if token is not None else None,
        version=readback.version,
        operation=operation,
        uuids=uuids,
        schema_fields=readback.schema_fields,
        # The standard `dataSource` facet. Every write door reaches lineage through this trailer, so
        # omitting it here withheld the URI from ALL of them — the facet was plumbed end to end and
        # reachable from nothing, the same shape `test_originator_reaches_the_event.py` pins.
        source_uri=readback.uri,
        # THE REF FOLLOWS THE WRITE, not just the READ. The version was already read off the right ref
        # above — for the reason this function's own docstring gives — and then the ref was dropped, so
        # the event recorded a number that names two different snapshots (a branch and main keep
        # independent version sequences). Measured on the installed pylance: main v2, a branch write
        # gives branch v3, a later main write gives main v3, different contents.
        branch=ref,
        branch_identifier=identifier,
        inputs=run_inputs(run),
        run=run,
        commits_rows=commits_rows,
        # The commit's own time, so a re-announcement of this commit is the same event ([[LH-497]]).
        event_time=readback.committed_at,
    )
