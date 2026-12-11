"""The tuple migrations: the code that brings the tuples a store already holds to the shape this image's model reads.

A change to ``model.fga`` that leaves tuples the model this image carries does not read, or reads differently, names a
migration here in its ``CHANGELOG.md`` entry. The catalog's boot runs each one the store has not run, once its image's
model is in the store and before the pod serves (``lakehouse.governed.auth_lifespan``), so an upgrade from git needs no
step at a door.

**The record is in the store.** Each migration that ran to its end leaves the tuple ``estate#tuple_migration`` naming
``tuple_migration:<id>`` on the estate's root, written after its last change, and "already run" is a read of those
tuples. The record travels with the tuples it describes: a store restored from a backup taken before a migration, or put
in place of another, holds no record of it and runs it, which a record kept in any other database would not. A migration
that fails leaves no record, so the next boot runs it again, and so does one that could not run to its end because the
publisher did not give it an input it needs (:class:`MigrationOutcome`): it logs the step it skipped and the migrations
left waiting behind it, leaves no record, runs none of those, and the boot goes on, so a later boot whose publisher
names the input finishes it and then runs the rest. No door writes or deletes a record (the raw tuple door refuses the
relation).

**What a migration must be,** since it may stop at any write and run again from the start, and since the pods of the
release before keep checking against their own model until the rollout replaces them:

- Idempotent: it reads what it changes from the store, paged to the end, and changes only what it found.
- Safe stopped half-way: each tuple it changes is found again by the same read, so a run stopped between two writes
  finds the rest.
- Safe beside the release before: it writes the shape the new model reads before it deletes the shape it replaces, so
  a grant both models give is found by each throughout the rollout, and what it deletes outright is only what the model
  this image carries does not read: a grant the new release takes back.
- Named, never inferred: a grant it takes from a principal names that principal from what the publisher knows
  (:class:`MigrationInputs`), so a grant another principal holds is never taken because it looks like the one meant.
- Run after every earlier one: the store runs them in :data:`MIGRATIONS`' order and runs none past one that has not run
  to its end, so a migration may rely on every earlier one's record.

**A migration announces nothing.** No announcer exists yet at boot, and none is owed: a migration takes from a service's
own account, which names nobody a notifier tells (the targeting contract, ``docs/COMMIT-EVENTS.md``: a service
account's principal names nobody), or a relation the model this image carries does not define, which confers nothing.
A change that takes a person's access is a door's or the declaration converge's, each of which announces its revoke.

A store created at this model holds no tuple of an old shape: each migration given its inputs runs on it, finds
nothing, and is recorded.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Final

from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.fga_writes import ClientTuple


log = logging.getLogger(__name__)

#: The relation on the estate's root that records a migration the store has run.
RECORD: Final = fga_reads.TUPLE_MIGRATION
#: The decision door's former governance probe, which the model this image carries does not define.
GOVERNANCE_PROBER: Final = "governance_prober"
#: The role that asks the decision door about any object.
DECIDER: Final = "decider"

#: Who the audit trail names for each tuple a migration writes or deletes.
ACTOR: Final = "system:tuple-migration"


class MigrationInputs(BaseModel):
    """What a migration is told about the estate it runs on, by the publisher that runs it."""

    model_config = ConfigDict(frozen=True)

    #: The estate's root object (``estate:<id>``), on which the declaration's grants and the records are held.
    root: str
    #: The OpenFGA user the release's former lineage service ran as, or ``None`` where the publisher cannot name it, in
    #: which case no ``decider`` is taken and the migration that takes it does not run to its end.
    lineage_account: str | None = None


class MigrationOutcome(BaseModel):
    """What one run of a migration did: how many tuples it changed, and the step it skipped for a missing input."""

    model_config = ConfigDict(frozen=True)

    #: How many tuples the run changed.
    changed: int
    #: The step the run skipped because its inputs lacked what the step needs, or ``None`` when it ran to its end. A run
    #: that skipped a step is not recorded and the migrations after it wait, so a boot given the input runs it again.
    skipped: str | None = None


class TupleMigration(BaseModel):
    """One tuple migration: its id, the model change it belongs to, and what it does to a store."""

    model_config = ConfigDict(frozen=True)

    #: The id its record names (``tuple_migration:<id>``); never reused, since a store that holds it skips the migration.
    id: str
    #: The ``CHANGELOG.md`` entry of the model change that left the tuples it changes.
    model_change: str
    #: Changes the store's tuples as its inputs direct; answers what it changed and any step it skipped.
    run: Callable[[OpenFgaClient, MigrationInputs], Awaitable[MigrationOutcome]]


async def _deleted(client: OpenFgaClient, tuples: list[ClientTuple]) -> int:
    """Delete ``tuples`` as a migration's, audited under :data:`ACTOR`; how many the store removed."""
    removed = await fga_writes.delete_tuples(client, tuples, actor=ACTOR, origin="tuple_migration")  # noqa: TID251 — the tuple migrations' revoking site
    return len(removed)


async def _lineage_account_leaves(client: OpenFgaClient, inputs: MigrationInputs) -> MigrationOutcome:
    """Take ``governance_prober`` on the root from every holder, and ``decider`` from the former lineage account alone.

    The model this image carries does not define ``governance_prober``, so no holder loses a power with it, and the raw
    tuple door refuses the relation, so only code removes it. ``decider`` is a role the model still defines and a client
    of the decision door may hold, so it is taken only from the account the publisher names as the lineage service's;
    where it names none, the probes go and the run reports that step skipped.
    """
    held = await fga_reads.read_all_tuples(client, obj=inputs.root)
    probes = [found for found in held if found.relation == GOVERNANCE_PROBER]
    decides = [found for found in held if found.relation == DECIDER and found.user == inputs.lineage_account]
    changed = await _deleted(client, decides) + await _deleted(client, probes)
    skipped = "the decider of the former lineage account, which the publisher does not name" if inputs.lineage_account is None else None
    return MigrationOutcome(changed=changed, skipped=skipped)


#: Every tuple migration, in the order a store runs them: a later one runs only once every earlier one is recorded, so
#: it may rely on each having run.
MIGRATIONS: Final = (
    TupleMigration(
        id="2026-12-03-lineage-account-leaves",
        model_change="2026-12-03: the decision door's governance probe is removed",
        run=_lineage_account_leaves,
    ),
)


def record_of(migration: TupleMigration, *, root: str) -> ClientTuple:
    """The tuple that records ``migration`` as run on the store whose estate root is ``root``."""
    return ClientTuple(user=fga_ids.tuple_migration_object(migration.id), relation=RECORD, object=root)


async def recorded(client: OpenFgaClient, *, root: str) -> frozenset[str]:
    """The ids of the migrations the store records as run, read from its root.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    held = await fga_reads.read_all_tuples(client, obj=root, relation=RECORD)
    return frozenset(fga_ids.tuple_migration_id(found.user) for found in held)


async def migrate(client: OpenFgaClient, inputs: MigrationInputs, *, service: str, store_id: str) -> list[str]:
    """Run, in order, each migration the store does not record, and record each that ran to its end; answer the ids
    recorded. The first migration that skipped a step for a missing input is logged with those left waiting behind it,
    and none is recorded or run from it on; the caller's boot goes on.

    The caller runs it on a client pinned to the model its image just published (a record is written under that model)
    and alone among the processes that publish to the store, so one replica's audit trail holds the changes. Its
    correctness does not rest on being alone: every migration is idempotent, and a record written twice is written once.
    ``service`` and ``store_id`` name the publisher and the store in the log lines, as ``openfga_provisioned`` does.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a read or a write; the migration it was running is not recorded,
            and those after it did not run.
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
