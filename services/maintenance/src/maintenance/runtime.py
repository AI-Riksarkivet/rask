"""Builds what the worker process runs on, once at its start, and stops it at its end.

A start that fails part-way stops what it had started. `standing` opens the stores the worker reads, `collaborators` its
signing key and the emitters that write its events.
"""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, SkipValidation

from lakehouse.database import Database, DatabaseSettings, database_dependency, open_database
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
    """The stores and the bus `/readyz` reports on. None of them makes the process unready.

    A task that fails on any of them is tried again, and the keys already read from the secret store outlast its outage.
    The blocking reads run on `threads`.
    """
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
    """What the process's health watch last found, or ready while there is no watch, as in read-only mode."""
    health = getattr(request.app.state, "health", None)
    return health.readiness() if isinstance(health, HealthWatch) else Readiness(status=ReadinessStatus.ready)


class Standing(BaseModel):
    """The worker's secret store (`None` where none is configured) and its pool on the catalog's database."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    secrets: SkipValidation[SecretStore | None]
    database: SkipValidation[Database]
    database_settings: DatabaseSettings


class Collaborators(BaseModel):
    """What the worker signs and emits its events with."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    #: `None` where no secret store or no identity is configured; events then go unsigned.
    signing: SigningKeyHolder[SigningKey] | None
    lineage: MaintenanceEmitter
    control: ControlEmitter

    def ready(self) -> bool:
        """Whether an event can be signed. The worker takes no task until it can."""
        return self.signing is None or self.signing.ready


def _control_sign(holder: SigningKeyHolder[SigningKey]) -> ControlSign:
    """Signs a control event as this service, which authenticates nobody and so never signs for a person."""
    return lambda envelope: attach_control_signature(envelope, key=holder.key(), identity=holder.identity)


@asynccontextmanager
async def standing(app: FastAPI, settings: MaintenanceSettings, loops: Supervisor) -> AsyncGenerator[Standing]:
    """Log in to the secret store, open the object store's session and the pool on the catalog's database.

    The start fails when the secret store or the object store admits no login. `loops` renews both sessions.
    """
    async with AsyncExitStack() as stack:
        register_lance_metrics()
        stack.callback(credentials.close_door_client)
        secrets = await stack.enter_async_context(secret_store_session(loops))
        # Exchanges the pod's projected ServiceAccount token for a store session. `None` means no token is configured, and
        # the key pair of the environment signs instead.
        store_session = await start_store_session(settings.web_identity, session_name="maintenance", duration_seconds=settings.s3_session_seconds, loops=loops)
        if store_session is None:
            require_env_pair(settings, prefix="MAINTENANCE")
        else:
            stack.push_async_callback(store_session.stop)
        app.state.store_session = store_session
        database_settings = DatabaseSettings()
        database = open_database(database_settings, application_name=DATABASE_APPLICATION_NAME)
        stack.push_async_callback(database.dispose)
        yield Standing(secrets=secrets, database=database, database_settings=database_settings)


@asynccontextmanager
async def collaborators(
    app: FastAPI, settings: MaintenanceSettings, loops: Supervisor, *, secrets: SecretStore | None, database: Database
) -> AsyncGenerator[Collaborators]:
    """Build the signing key's holder and the two emitters, and attach the holder to `app` for the readiness probe.

    The lineage emitter writes rows of `rask.events_owed` on `database`; the catalog's relay publishes them. A control
    event is signed here and written by the catalog's door.
    """
    async with AsyncExitStack() as stack:
        signing = make_signing_holder(secrets=secrets, identity=settings.signing_identity, load_key=SigningKey.from_seed, parse_published=parse_published_keys)
        attach_signing(app, signing)
        lineage = make_emitter(
            enabled=settings.lineage_emit_enabled,
            database=database,
            job_namespace="maintenance",  # the service; the job's own name is the operation's, `expire_versions.<table_id>`
            dataset_namespace=settings.lineage_dataset_namespace,
            # The identity this service presents to the catalog, so an event and the catalog name one actor.
            author=settings.catalog_service_identity,
            signing=signing,
        )
        control = make_control_emitter(
            enabled=settings.control_emit_enabled,
            sign=_control_sign(signing) if signing is not None else None,
        )
        # Started last, so the probes answer while the key is awaited. A worker without its key takes no task and heals
        # in place once the key is published.
        if signing is not None:
            await signing.start(loops)
            stack.push_async_callback(signing.stop)
        yield Collaborators(signing=signing, lineage=lineage, control=control)
