"""What an endpoint that commits to a table stamps on the commit, records of its inputs, and announces after it."""

from collections.abc import Mapping
from uuid import UUID

from catalog.api.authz import write_doors
from catalog.api.dependencies import Resolver
from catalog.api.security import Caller
from catalog.core import run_context, version_retention
from catalog.core.lineage_emit import LineageEmitter, UuidReader, emit_write_event, run_inputs
from catalog.core.run_context import RunContext, RunInput
from catalog.services import provenance
from catalog.services.table_claims import DoorTable
from catalog.services.tables.versions import CommitReadback
from lakehouse.database import Database
from lakehouse.governed import fga_ids


def door_stamp(token: Caller | None, operation: str, run: RunContext | None = None) -> dict[str, str]:
    """The transaction properties to put on a commit: the caller, the operation it is announced as, and the run if any."""
    return run_context.commit_properties(run, author=token.subject if token is not None else None, operation=operation)


async def seen_inputs(resolver: Resolver, declared: Mapping[str, RunInput]) -> list[provenance.SeenTable]:
    """The inputs `write_doors.declared_inputs` answered, each with its uuid, its name and its location."""
    seen: list[provenance.SeenTable] = []
    for input_uuid, entry in declared.items():
        resolved = await resolver.table(list(entry.table))
        seen.append(provenance.SeenTable(uuid=UUID(input_uuid), name=fga_ids.canonical_object_id(entry.table), location=resolved.location))
    return seen


async def declare_inputs(*, database: Database, resolver: Resolver, run: RunContext | None, table: DoorTable) -> dict[str, RunInput]:
    """Have `table` record the inputs `run` names as the provenance of its next commit.

    Returns:
        The inputs, each keyed by its table's uuid, to pass to `emit_committed_write`; empty for a run that names none.

    Raises:
        InvalidInputError: A declared input names no table.
    """
    declared = await write_doors.declared_inputs(resolver, run)
    if declared:
        table.declares(provenance.Declaration(database, inputs=await seen_inputs(resolver, declared)))
    return declared


async def emit_committed_write(
    emitter: LineageEmitter,
    segments: list[str],
    *,
    table: DoorTable,
    token: Caller | None,
    operation: str,
    readback: CommitReadback,
    branch: str | None,
    uuids: UuidReader,
    run: RunContext | None = None,
    declared: Mapping[str, RunInput] | None = None,
    commits_rows: bool = False,
) -> None:
    """Announce a write that is committed.

    Args:
        emitter: The lineage emitter.
        segments: The table's name.
        table: The table the endpoint resolved. The event names its uuid and location: the name may lead to another
            table by now.
        token: The caller, named as the author.
        operation: The operation the event names.
        readback: What the write answered about its commit. A new read of the table would show the latest version, which
            may be another writer's.
        branch: The branch the write committed to, or `None` for main. A branch counts its own versions.
        uuids: Reads the uuid of the table's namespace.
        run: The run the writer named.
        declared: The run's inputs, as `declare_inputs` answered them, so that one renamed or dropped since is still
            named by its uuid.
        commits_rows: Whether the commit added rows. A first version that does is announced as a write.
    """
    await emit_write_event(
        emitter,
        segments,
        author=token.subject if token is not None else None,
        version=readback.version,
        operation=operation,
        uuids=uuids,
        known=await uuids.table(segments, location=table.location, uuid=table.resolved.uuid),
        schema_fields=readback.schema_fields,
        source_uri=readback.uri,
        # A request may name main; the event records main as no branch.
        branch=version_retention.recorded_branch(branch),
        # A branch deleted and made again counts from the start, so its name and a version could mean two commits.
        branch_identifier=readback.branch_identifier,
        inputs=run_inputs(run, judged=declared),
        run=run,
        commits_rows=commits_rows,
        # The commit's own time and transaction, so that announcing it again makes the same event.
        event_time=readback.committed_at,
        transaction_uuid=readback.transaction_uuid,
    )
