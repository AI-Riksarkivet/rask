"""The code that brings the tuples a store already holds to the shape this image's model reads.

A change to `model.fga` that leaves old tuples behind names its migration in `CHANGELOG.md`. The publisher's boot runs each
one the store has not recorded, after it publishes the model and before the pod serves. The record is a tuple in the store
itself, so a store restored from an older backup runs the migration again.

A migration may stop at any write and run again from the start, while pods of the previous release still check against
their own model. So each one must:

- be idempotent, and find by the same read whatever an interrupted run left;
- write the new shape before it deletes the old one, and delete outright only what this image's model does not read;
- name the principal it takes a grant from out of `MigrationInputs`, never infer it from the tuples.

No event is announced for what a migration changes. One that takes a person's access belongs in a door, which announces it.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from itertools import batched
from typing import Final

from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.fga_writes import ClientTuple


log = logging.getLogger(__name__)

#: The relation on the estate's root that records a migration the store has run.
RECORD: Final = fga_reads.TUPLE_MIGRATION
#: A relation of an earlier model, which this image's model does not define.
GOVERNANCE_PROBER: Final = "governance_prober"
#: The role that asks the decision door about any object.
DECIDER: Final = "decider"

#: How long a migration may read the whole store. The chart's startup probe ends a boot after 300 s, and by default the
#: database gives up the lock that keeps a second replica out after as long.
_CENSUS_SECONDS: Final = 240.0

#: Who the audit trail names for each tuple a migration writes or deletes.
ACTOR: Final = "system:tuple-migration"


class MigrationInputs(BaseModel):
    """What the publisher tells a migration about the estate it runs on."""

    model_config = ConfigDict(frozen=True)

    #: The estate's root object (`estate:<id>`), which holds the records.
    root: str
    #: The OpenFGA user the release's former lineage service ran as, or `None` where the publisher cannot name it. Then no
    #: `decider` is taken and the migration that takes it is left unrecorded.
    lineage_account: str | None = None


class MigrationOutcome(BaseModel):
    """What one run of a migration did."""

    model_config = ConfigDict(frozen=True)

    #: How many tuples the run changed.
    changed: int
    #: The step the run skipped for a missing input, or `None` when it ran to its end.
    skipped: str | None = None


class TupleMigration(BaseModel):
    """One tuple migration: its id, the model change it belongs to, and what it does to a store."""

    model_config = ConfigDict(frozen=True)

    #: The id its record names. Never reuse one: a store that holds it skips the migration.
    id: str
    #: The `CHANGELOG.md` entry of the model change that left the tuples behind.
    model_change: str
    run: Callable[[OpenFgaClient, MigrationInputs], Awaitable[MigrationOutcome]]


async def _deleted(client: OpenFgaClient, tuples: Sequence[ClientTuple]) -> int:
    """Delete `tuples`, audited under `ACTOR`; how many the store removed."""
    removed = await fga_writes.delete_tuples(client, tuples, actor=ACTOR, origin="tuple_migration")  # noqa: TID251 — the tuple migrations' revoking site
    return len(removed)


async def _lineage_account_leaves(client: OpenFgaClient, inputs: MigrationInputs) -> MigrationOutcome:
    """Take `governance_prober` on the root from every holder, and `decider` from the former lineage account alone.

    Another client may still hold `decider`, so it is taken only from the account the publisher names.
    """
    held = await fga_reads.read_all_tuples(client, obj=inputs.root)
    probes = [found for found in held if found.relation == GOVERNANCE_PROBER]
    decides = [found for found in held if found.relation == DECIDER and found.user == inputs.lineage_account]
    changed = await _deleted(client, decides) + await _deleted(client, probes)
    skipped = "the decider of the former lineage account, which the publisher does not name" if inputs.lineage_account is None else None
    return MigrationOutcome(changed=changed, skipped=skipped)


async def _projects_name_their_warehouses(client: OpenFgaClient, _inputs: MigrationInputs) -> MigrationOutcome:
    """Write the `child` tuple on the project of each warehouse that names a project and is not named back."""
    counted = await fga_reads.census(client, deadline_seconds=_CENSUS_SECONDS)
    missing = [
        ClientTuple(user=warehouse, relation="child", object=project)
        for warehouse, projects in sorted(counted.parents.items())
        if warehouse.startswith("warehouse:")
        for project in projects
        if project not in counted.named_by.get(warehouse, [])
    ]
    for batch in batched(missing, fga_writes.TUPLES_PER_WRITE, strict=False):
        await fga_writes.write_tuples(client, list(batch), actor=ACTOR, origin="tuple_migration")  # noqa: TID251 — the tuple migrations' writing site
    return MigrationOutcome(changed=len(missing))


#: Every tuple migration, in the order a store runs them. A later one runs only once every earlier one is recorded.
MIGRATIONS: Final = (
    TupleMigration(
        id="2026-12-03-lineage-account-leaves",
        model_change="2026-12-03: the decision door's governance probe is removed",
        run=_lineage_account_leaves,
    ),
    TupleMigration(
        id="2026-12-26-a-project-names-its-warehouses",
        model_change="2026-12-26: a project is seen by whoever sees something in it",
        run=_projects_name_their_warehouses,
    ),
)


def record_of(migration: TupleMigration, *, root: str) -> ClientTuple:
    """The tuple that records `migration` as run on the store whose estate root is `root`."""
    return ClientTuple(user=fga_ids.tuple_migration_object(migration.id), relation=RECORD, object=root)


async def recorded(client: OpenFgaClient, *, root: str) -> frozenset[str]:
    """The ids of the migrations the store records as run.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    held = await fga_reads.read_all_tuples(client, obj=root, relation=RECORD)
    return frozenset(fga_ids.tuple_migration_id(found.user) for found in held)


async def migrate(client: OpenFgaClient, inputs: MigrationInputs, *, service: str, store_id: str) -> list[str]:
    """Run, in order, each migration the store does not record, and record each that ran to its end.

    It stops at the first migration that skipped a step for a missing input: that one stays unrecorded, the later ones
    wait, and the boot goes on.

    Args:
        client: A client pinned to the model this image published.
        inputs: What the publisher knows about the estate.
        service: The publisher, for the log lines.
        store_id: The store, for the log lines.

    Returns:
        The ids recorded.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer. The migration that was running is not recorded.
    """
    held = await recorded(client, root=inputs.root)
    ran: list[str] = []
    for at, migration in enumerate(MIGRATIONS):
        if migration.id in held:
            continue
        outcome = await migration.run(client, inputs)
        if outcome.skipped is not None:
            waiting = [later.id for later in MIGRATIONS[at + 1 :] if later.id not in held]
            log.warning(
                "openfga_tuple_migration_step_skipped",
                extra={
                    "service": service,
                    "store_id": store_id,
                    "migration": migration.id,
                    "step": outcome.skipped,
                    "changed": outcome.changed,
                    "waiting": waiting,
                },
            )
            break
        await fga_writes.write_tuples(client, [record_of(migration, root=inputs.root)], actor=ACTOR, origin="tuple_migration")  # noqa: TID251 — the record
        log.info(
            "openfga_tuple_migration_ran",
            extra={
                "service": service,
                "store_id": store_id,
                "migration": migration.id,
                "model_change": migration.model_change,
                "changed": outcome.changed,
                "lineage_account": inputs.lineage_account,
            },
        )
        ran.append(migration.id)
    log.info(
        "openfga_tuple_migrations_current",
        extra={"service": service, "store_id": store_id, "root": inputs.root, "ran": ran, "already_recorded": sorted(held)},
    )
    return ran


__all__ = [
    "ACTOR",
    "DECIDER",
    "GOVERNANCE_PROBER",
    "MIGRATIONS",
    "RECORD",
    "MigrationInputs",
    "MigrationOutcome",
    "TupleMigration",
    "migrate",
    "record_of",
    "recorded",
]
