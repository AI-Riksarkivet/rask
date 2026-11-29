"""What maintenance's worker process stands on (ADR 0198).

The worker (:mod:`maintenance.worker`) runs the queue's tasks and pulls the commit lane. It reads the store under this
service's session, its secrets under its session with the secret store and the catalog's database under its own base role
(:func:`standing`), and signs and emits with its signing key, the connection its events are published on and the two
emitters (:func:`collaborators`). Each is built once at the process's start and stopped at its end, and a
start that fails part-way stops what it had started.
"""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, SkipValidation

from lakehouse.database import Database, DatabaseSettings, database_dependency, open_database
from lakehouse.events.bus import Bus, bus_session
from lakehouse.events.control_emit import ControlEmitter, ControlSign, make_control_emitter
from lakehouse.events.signing import SigningKey, attach_control_signature, parse_published_keys
from lakehouse.governed.secrets import SecretStore, secret_store_session
from lakehouse.governed.signing_key import SigningKeyHolder, attach_signing, make_signing_holder, secret_store_dependency
from lakehouse.lance_metrics import register_lance_metrics
from lakehouse.process.health import Dependency, HealthWatch
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.supervision import Supervisor
from lakehouse.schemas.health import Readiness, ReadinessStatus
from lakehouse.storage.objectfs import store_dependency
from lakehouse.storage.store_session import require_env_pair, start_store_session
from maintenance.core.config import DATABASE_APPLICATION_NAME, MaintenanceSettings, MaintenanceStore
from maintenance.core.lineage_emit import MaintenanceEmitter, make_emitter
from maintenance.services import credentials


if TYPE_CHECKING:
    from maintenance.services.queue import TaskQueue


def reported_health(
    settings: MaintenanceStore, queue: TaskQueue | None, *, secrets: SecretStore | None, database_settings: DatabaseSettings, threads: ThreadSet
) -> HealthWatch:
    """What a maintenance process reports in `/readyz` and gates on none of (ADR 0203): the object store under its own
    session (the control root's listing), which a task the store fails is retried against; the catalog's database at
    ``database_settings``, without whose policies a pass decides nothing and is tried again; the bus its queue is on,
    which delivers again what the process could not take; and ``secrets``, the secret store it reads keys from, whose
    keys it already read carry it through. The blocking reads run on ``threads``, the process's own."""
    dependencies = [
        store_dependency(settings.resolved_control_root, settings.storage_options, required=False, threads=threads),
        database_dependency(database_settings, threads=threads, application_name=DATABASE_APPLICATION_NAME),
    ]
    if queue is not None:
        dependencies.append(Dependency(name="bus", read=queue.answering, required=False))
    if secrets is not None:
        dependencies.append(secret_store_dependency(secrets, threads))
    return HealthWatch(dependencies)


async def reported_readiness(request: Request) -> Readiness:
    """`/readyz`'s answer from what the process's health watch last found; ready while it keeps none, as through a
    read-only window, when the worker connects to no bus."""
    health: HealthWatch | None = getattr(request.app.state, "health", None)
    return health.readiness() if health is not None else Readiness(status=ReadinessStatus.ready)


class Standing(BaseModel):
    """What the worker stands on: its session with its secret store (``None`` for a stack with none), and its pool on the
    catalog's database with the settings it was opened with."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    secrets: SkipValidation[SecretStore | None]
    database: SkipValidation[Database]
    database_settings: DatabaseSettings


class Collaborators(BaseModel):
    """What the worker runs its tasks with, built once at its start."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    #: This service's signing key, or ``None`` for a stack with no store or no identity.
    signing: SigningKeyHolder[SigningKey] | None
    lineage: MaintenanceEmitter
    control: ControlEmitter
    #: The connection the purge's control events go out on, or ``None`` for a worker that emits none. Nothing stages a
    #: control event here, so one emitted while that connection is away would be lost.
    announcing_on: Bus | None

    def ready(self) -> bool:
        """Whether what a pass emits can be signed, and what nothing stages can be sent: a worker waiting for its key,
        or for the connection its control events go out on, takes no task."""
        return (self.signing is None or self.signing.ready) and (self.announcing_on is None or self.announcing_on.connected)


def _control_sign(holder: SigningKeyHolder[SigningKey]) -> ControlSign:
    """The purge's control events, signed as this service with no delegation: maintenance authenticates nobody, so the
    actor it stamps is itself (`purge.ACTOR`) and it never signs for a person."""
    return lambda envelope: attach_control_signature(envelope, key=holder.key(), identity=holder.identity)


@asynccontextmanager
async def standing(app: FastAPI, settings: MaintenanceSettings, loops: Supervisor) -> AsyncGenerator[Standing]:
    """The secret store's login, the object store's session and the pool on the catalog's database, their loops on
    ``loops``, stopped on the way out."""
    async with AsyncExitStack() as stack:
        register_lance_metrics()  # Lance-native IO metrics onto the global MeterProvider
        stack.callback(credentials.close_door_client)
        # MAINTENANCE LOGS IN TO ITS SECRET STORE ITSELF ([[XC-199]]), before it serves or takes a task, and its start
        # fails when the store never admits it. A loop of `loops` then logs in again once half the store token's lease
        # is used, or as soon as the store no longer honours it. Nothing for a stack with no secret store.
        secrets = await stack.enter_async_context(secret_store_session(loops))
        # MAINTENANCE HOLDS NO STORE KEY ([[XC-084]], ADR 0170). Its identity at the store is the ServiceAccount token its
        # pod projects for the store's audience, exchanged here for a session before the first read, failing the start
        # closed if none is issued, then exchanged again once half the session's life is used. Its own reads and records
        # sign with that session; every rewrite signs with its table's vend. With no token (the offline and Dagger lanes)
        # the environment's pair signs, and is refused here when either half is missing.
        store_session = await start_store_session(settings.web_identity, session_name="maintenance", duration_seconds=settings.s3_session_seconds, loops=loops)
        if store_session is None:
            require_env_pair(settings, prefix="MAINTENANCE")
        else:
            stack.push_async_callback(store_session.stop)
        app.state.store_session = store_session
        # MAINTENANCE READS THE CATALOG'S DATABASE AS ITS OWN BASE ROLE (ADR 0230 §9): the policy that governs a table,
        # on a credential the secret store issues it, which reaches the pod as files read again at each new connection.
        database_settings = DatabaseSettings()
        database = open_database(database_settings, application_name=DATABASE_APPLICATION_NAME)
        stack.push_async_callback(database.dispose)
        yield Standing(secrets=secrets, database=database, database_settings=database_settings)


@asynccontextmanager
async def collaborators(app: FastAPI, settings: MaintenanceSettings, loops: Supervisor, *, secrets: SecretStore | None) -> AsyncGenerator[Collaborators]:
    """Build what the worker emits with (its signing key, read under ``secrets``, its connection to the bus for events
    and the two emitters), publish the key on ``app.state`` for the readiness probe that reads it there, keep the key's
    and the connection's loops on ``loops``, and stop it all on the way out."""
    async with AsyncExitStack() as stack:
        # ONE CONNECTION TO THE BUS for both emitters, lineage (data) and control (governance), as this service's own
        # bus user ([[XC-199]], `lakehouse.events.bus`), beside the work queue's (ADR 0198). Held when either emits; a loop of
        # `loops` connects it behind the start, so a pass runs, and stages what it emits, while the bus is away.
        emits = settings.lineage_emit_enabled or settings.control_emit_enabled
        bus = await stack.enter_async_context(bus_session(loops)) if emits else None
        # THIS SERVICE'S OWN SIGNING KEY ([[LH-064]]), or None for a stack with no store or no identity. It is also the
        # author every event stamps, which the emitter checks at construction: a verifier refuses a signer that is not
        # its event's author.
        signing = make_signing_holder(secrets=secrets, identity=settings.signing_identity, load_key=SigningKey.from_seed, parse_published=parse_published_keys)
        attach_signing(app, signing)
        lineage = make_emitter(
            enabled=settings.lineage_emit_enabled,
            bus=bus,
            topic=settings.lineage_topic,
            job_namespace=settings.lineage_job_namespace,
            dataset_namespace=settings.lineage_dataset_namespace,
            timeout_seconds=settings.publish_timeout_seconds,
            outbox_uri=settings.lineage_outbox_uri,
            storage_options=settings.storage_options,
            # The SAME identity this service presents at the catalog's service door, so the graph and the
            # catalog cannot disagree about who maintained a dataset. A signer must sign as it: the emitter refuses to
            # be built with a key for any other identity.
            author=settings.catalog_service_identity,
            signing=signing,
        )
        # #79: the expired-trash purge announces each reclamation on the catalog's control topic. A no-op
        # when off, never a half-configured transport that looks like it publishes.
        control = make_control_emitter(
            enabled=settings.control_emit_enabled,
            bus=bus,
            timeout_seconds=settings.publish_timeout_seconds,
            service="maintenance",
            # SIGNED AS THIS SERVICE ([[XC-078]]) with the holder its lineage signs with; None for a stack with no store
            # or no identity. Nothing stages a control event here, so one the purge emits while the key is unresolved is
            # withheld and counted, never published unsigned.
            sign=_control_sign(signing) if signing is not None else None,
        )
        # RESOLVED LAST, so the probes answer from the moment the process starts whether or not the key resolved: a
        # worker waiting for its key takes no task, reports itself not ready, and heals in place when the key is
        # published.
        if signing is not None:
            await signing.start(loops)
            stack.push_async_callback(signing.stop)
        yield Collaborators(signing=signing, lineage=lineage, control=control, announcing_on=bus if settings.control_emit_enabled else None)
