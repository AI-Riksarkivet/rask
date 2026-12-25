"""The catalog's FastAPI application, and what its start builds and its stop releases."""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import partial
from typing import Final, Literal, cast, get_args

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespace, LanceNamespaceError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from starlette.middleware import Middleware
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception_type, stop_never, wait_exponential

from catalog.api import idempotency
from catalog.api.commit_feed_verdicts import Verdicts
from catalog.api.control_lane import STREAM as CONTROL_STREAM
from catalog.api.control_lane import TOPIC as CONTROL_TOPIC
from catalog.api.control_lane import ControlLane, create_signature_refused_series
from catalog.api.dependencies import app_wire
from catalog.api.events_relay import attach_filings_resume, attach_published_keys
from catalog.api.load_shed import WriteConcurrencyLimitMiddleware, commit_feed_seats, is_bulk_write
from catalog.api.maintenance_mode import maintenance_refusal
from catalog.api.path_reading import EscapedSlashRefusal, PathReadingMiddleware
from catalog.api.refusal_gate import RefusalGate
from catalog.api.row_doors import RowDoors, open_rows, rows_dependency
from catalog.api.security import authenticate, judge
from catalog.api.signing_gate import commit_ids_ready_check, unsigned_refusal
from catalog.api.timers import start_timers
from catalog.api.v1.endpoints import commit_events
from catalog.api.v1.router import api_router
from catalog.api.warehouse_grant_backfill import backfill
from catalog.core.commit_ids import STATE as COMMIT_IDS_STATE
from catalog.core.commit_ids import CommitIdKeyHolder, CommitIds, make_commit_ids
from catalog.core.config import DATABASE_APPLICATION_NAME, Settings, get_settings
from catalog.core.control_signing import control_sign
from catalog.core.namespace import NamespaceConnections
from catalog.core.scan_bounds import PROCESS_BATCH_ROWS
from catalog.core.schema import require_schema
from catalog.core.vending import EncryptionAtRest, make_vendor
from catalog.services import commit_attempts, commit_authors, committed_files, managed_versions, owed_publisher, warehouses
from catalog.services.owed_control import make_catalog_control
from catalog.services.owed_lineage import JOB_NAMESPACE, LineageWiring, make_emitter
from catalog.services.owed_publisher import PUBLISH_TIMEOUT_SECONDS, OwedPublisher
from catalog.services.row_locks import store_work
from lakehouse.database import Database, database_dependency, open_database
from lakehouse.events.bus import Bus, bus_dependency, bus_session
from lakehouse.events.signing import SigningKey, parse_published_keys
from lakehouse.governed import fga_ids
from lakehouse.governed.admission import judge_before_the_body
from lakehouse.governed.auth_lifespan import BootFailure, Publisher, attach_auth, openfga_dependency
from lakehouse.governed.fga_provision import dispose as fga_dispose
from lakehouse.governed.secrets import SecretStore, secret_store_session
from lakehouse.governed.settings import assert_authentication_configured
from lakehouse.governed.signing_key import SigningKeyHolder, attach_signing, make_signing_holder, secret_store_dependency, signing_ready_check
from lakehouse.lance_metrics import register_lance_metrics
from lakehouse.process.health import Dependency, HealthWatch
from lakehouse.process.lifecycle import mark_draining, mark_started, mark_starting
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.supervision import Supervisor
from lakehouse.process.turns import loop_turn, turn_failed
from lakehouse.schemas.health import Readiness
from lakehouse.service_app.body_limit import BulkBodies
from lakehouse.service_app.factory import build_service_app
from lakehouse.storage.objectfs import store_dependency
from lakehouse.storage.outage import reads_as_store_outage
from lakehouse.storage.store_session import require_env_pair, start_store_session


log = logging.getLogger(__name__)

#: The wait before the estate warehouse's row is tried again: it doubles from the first value up to the second.
_ESTATE_RETRY_FIRST_SECONDS = 1.0
_ESTATE_RETRY_MAX_SECONDS = 60.0
#: The errors that say by their type that a dependency did not answer.
_OUTAGE_TYPES: Final = (ServiceUnavailableError, ConnectionError, TimeoutError)
#: The most of an error's text that is logged.
_ERROR_TEXT_CHARS: Final = 300

_failed_tries = metrics.get_meter("lance.catalog").create_counter(
    "catalog.estate_warehouse.failed",
    unit="{try}",
    description="Failed tries to write the estate warehouse's row when the catalog starts. Each is tried again. The kind is "
    "`outage` when the store did not answer, and `fault` for any other failure.",
)
type _TryFailure = Literal["outage", "fault"]

#: How the chart ends the names of two ServiceAccounts. No service runs as the second any more, but grants made to it may
#: remain.
_CATALOG_ACCOUNT: Final = "-sa-catalog"
_LINEAGE_ACCOUNT: Final = "-sa-lineage"


def _former_lineage_user(settings: Settings) -> str | None:
    """The OpenFGA user of the release's former lineage service, whose grants the tuple migrations still look for.

    `None` when `LANCE_OWN_ACCOUNTS` names no account of the catalog.
    """
    for account in settings.own_accounts:
        if account.endswith(_CATALOG_ACCOUNT):
            return fga_ids.user_object(account.removesuffix(_CATALOG_ACCOUNT) + _LINEAGE_ACCOUNT)
    return None


def _failure_kind(exc: Exception) -> _TryFailure:
    """Whether the store did not answer, or something failed that waiting will not mend, such as a 403 or a bug."""
    if isinstance(exc, _OUTAGE_TYPES) or reads_as_store_outage(exc):
        return "outage"
    return "fault"


class _FailedTries:
    """Counts and logs each failed try. The traceback is logged only when the failure differs from the one before."""

    def __init__(self) -> None:
        self._previous: tuple[type[BaseException], _TryFailure] | None = None

    def __call__(self, retry_state: RetryCallState) -> None:
        exc = retry_state.outcome.exception() if retry_state.outcome is not None else None
        if not isinstance(exc, Exception):
            return
        kind = _failure_kind(exc)
        _failed_tries.add(1, {"lance.catalog.kind": kind})
        changed = (type(exc), kind) != self._previous
        self._previous = (type(exc), kind)
        log.warning(
            "estate_warehouse_error",
            extra={
                "error": str(exc)[:_ERROR_TEXT_CHARS],
                "error_type": type(exc).__name__,
                "kind": kind,
                "retry_in_seconds": retry_state.next_action.sleep if retry_state.next_action is not None else None,
            },
            exc_info=exc if changed else None,
        )


async def _ensure_estate_warehouse(app: FastAPI) -> None:
    """Write the estate warehouse's row, trying again until it succeeds.

    Raises:
        InternalError: The app was started without its settings or its connections.
    """
    settings = app_wire(app, "settings", Settings)
    connections = app_wire(app, "connections", NamespaceConnections)
    for kind in get_args(_TryFailure.__value__):
        # An alert on an increase misses the first failure unless the series already stands at 0.
        _failed_tries.add(0, {"lance.catalog.kind": kind})

    @loop_turn()
    async def ensure() -> None:
        namespace = await run_in_threadpool(connections.connection, settings)
        await run_in_threadpool(warehouses.ensure_catalog_row, namespace, settings.estate_warehouse)

    # Never give up: a task that ends stops the process, and a fault all replicas meet would stop every one of them.
    holding = AsyncRetrying(
        retry=retry_if_exception_type(Exception),
        wait=wait_exponential(multiplier=_ESTATE_RETRY_FIRST_SECONDS, max=_ESTATE_RETRY_MAX_SECONDS),
        stop=stop_never,
        before_sleep=_FailedTries(),
    )
    await holding(ensure)


@loop_turn()
async def _backfill_warehouse_grants(app: FastAPI) -> None:
    """Write the grants that existing warehouses lack. A failure is logged and changes nothing."""
    try:
        seen, written, failures = await backfill(
            app_wire(app, "settings", Settings), app_wire(app, "fga", OpenFgaClient, none_is_off=True), database=app_wire(app, "database", Database)
        )
    except Exception as exc:
        log.warning("warehouse_grant_backfill_error", extra={"error": str(exc)}, exc_info=exc)
        turn_failed(type(exc))
        return
    if seen:
        log.info("warehouse_grant_backfill_done", extra={"warehouses": seen, "tuples": written, "failures": len(failures)})


#: The read-ahead `bound_lance_scans` gives every scan. Lance's own is 2 GiB on pylance 15.0.0
#: (`rust/lance-table-runtime/src/fragment/read_defaults.rs:70` at v15.0.0).
_SCAN_IO_BUFFER_BYTES: Final = 32 << 20


def bound_lance_scans() -> None:
    """Bound the memory of every scan in this process, through Lance's environment variables. One already set is kept.

    Call it before the first scan. The native backend builds its own scanners, so no scanner option can bound them. A cap on
    a query's `k` is not enough either: a vector search without an index reads the whole column. A scan the catalog builds
    itself is given its batch size (`scan_bounds.rows_a_batch`). The last two variables are undocumented, so test their
    effect again when pylance is upgraded.
    """
    os.environ.setdefault("LANCE_DEFAULT_IO_BUFFER_SIZE", str(_SCAN_IO_BUFFER_BYTES))
    os.environ.setdefault("LANCE_DEFAULT_BATCH_SIZE", str(PROCESS_BATCH_ROWS))
    os.environ.setdefault("LANCE_DEFAULT_FRAGMENT_READAHEAD", "1")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = get_settings()
    app.state.settings = settings
    mark_starting(app)
    # Authentication is off by default. Without this check a catalog started with no configuration would serve anyone.
    assert_authentication_configured(
        oidc_enabled=settings.oidc_enabled,
        insecure_allow_unauthenticated=settings.insecure_allow_unauthenticated,
    )
    register_lance_metrics()
    bound_lance_scans()
    # The stack releases what was built, in reverse, also when the start fails half way.
    async with AsyncExitStack() as stack:
        # A supervised loop that ends unasked ends the process.
        loops = await stack.enter_async_context(Supervisor())
        await _build(app, settings, stack=stack, loops=loops)
        # Pushed last, so that the loops stop before the clients they use are closed.
        stack.push_async_callback(loops.stop)
        mark_started(app)
        try:
            yield
        finally:
            mark_draining(app)


async def _build(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> None:
    """Build what the catalog serves with on `app.state`, push each release onto `stack`, and start the loops."""
    await _open_the_database(app, settings, stack=stack)
    secrets, namespace = await _open_the_store(app, settings, stack=stack, loops=loops)
    await _attach_authorization_and_vending(app, settings, stack=stack, loops=loops)
    # Entered before everything that publishes, so it is closed after them. It connects in the background: the catalog
    # serves while the bus is away. `None` when no bus is configured.
    bus = await stack.enter_async_context(bus_session(loops, settings.bus))

    signing = make_signing_holder(secrets=secrets, identity=settings.signing_identity, load_key=SigningKey.from_seed, parse_published=parse_published_keys)
    attach_signing(app, signing)
    attach_published_keys(app, secrets)
    attach_filings_resume(app)
    commit_ids = make_commit_ids(secrets)
    setattr(app.state, COMMIT_IDS_STATE, commit_ids)
    _attach_emitters(app, settings, bus=bus, signing=signing, commit_ids=commit_ids)
    # A missing key does not stop the start. The catalog reports itself not ready until the key is there.
    if signing is not None:
        await signing.start(loops)
        stack.push_async_callback(signing.stop)
    if isinstance(commit_ids, CommitIdKeyHolder):
        await commit_ids.start(loops)
        stack.push_async_callback(commit_ids.stop)
    rows = open_rows(app, settings, stack=stack)
    # A backend that cannot name its namespace is still ready.
    with suppress(LanceNamespaceError):
        app.state.readiness_facts = {"namespace": str(namespace.namespace_id())}
    dependencies = _dependencies(app, settings, bus, secrets=secrets, threads=loops.threads)
    app.state.health = HealthWatch([*dependencies, *rows_dependency(rows)])
    app.state.health.watch(loops)
    if settings.background_work:
        # Last, because a tick uses everything on `app.state`.
        _start_the_background_work(app, settings, bus, loops=loops)


def _start_the_background_work(app: FastAPI, settings: Settings, bus: Bus | None, *, loops: Supervisor) -> None:
    """Start the backfills, the control lane and the timers."""
    # A warehouse gets its grants once, when it is created, from `LANCE_FGA_MAINTAINERS`. A maintainer added later has none
    # on the older warehouses until this runs. In the background, so a slow OpenFGA does not delay readiness.
    loops.start("warehouse-grant-backfill", partial(_backfill_warehouse_grants, app))
    loops.start("estate-warehouse", partial(_ensure_estate_warehouse, app))
    _follow_control_events(app, settings, bus, loops=loops)
    start_timers(app, settings, loops)


async def _open_the_database(app: FastAPI, settings: Settings, *, stack: AsyncExitStack) -> None:
    """Open the catalog's database, and refuse to start against a schema this image was not built for.

    Raises:
        SchemaMismatchError: The schema is behind this image, or ahead of it and no longer serves it.
        ServiceUnavailableError: The database did not answer.
    """
    database = open_database(settings, application_name=DATABASE_APPLICATION_NAME)
    stack.push_async_callback(database.dispose)
    await require_schema(database)
    app.state.database = database


async def _open_the_store(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> tuple[SecretStore | None, LanceNamespace]:
    """Log in to the secret store, start the object-store session and open the estate's namespace.

    The start fails when either store never admits the catalog.

    Returns:
        The secret store, or `None` when none is configured, and the namespace.
    """
    secrets = await stack.enter_async_context(secret_store_session(loops))
    # The session exchanges the pod's token for a short-lived credential and renews it in the background. Keep no copy of the
    # credential: read `settings.storage_options` at each use.
    store_session = await start_store_session(settings.web_identity, session_name="catalog", duration_seconds=settings.s3_session_seconds, loops=loops)
    if store_session is None:
        # No token is configured, as in tests, so the key pair of the environment signs.
        require_env_pair(settings, prefix="LANCE")
    else:
        stack.push_async_callback(store_session.stop)
    app.state.store_session = store_session
    connections = NamespaceConnections()
    app.state.connections = connections
    namespace = connections.connection(settings)  # fail fast if storage misconfigured
    if settings.background_work:
        # Tried here so that the first request finds it: a name in the estate's warehouse does not exist without the row.
        try:
            await run_in_threadpool(warehouses.ensure_catalog_row, namespace, settings.estate_warehouse)
        except Exception as exc:  # noqa: BLE001 — `_ensure_estate_warehouse` tries again
            log.warning("estate_warehouse_row_deferred", extra={"error": str(exc)})
    return secrets, namespace


async def _attach_authorization_and_vending(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> None:
    """Attach authentication, authorization and the credential vendor."""
    stack.push_async_callback(fga_dispose, app)
    await attach_auth(
        app,
        settings,
        service="catalog",
        loops=loops,
        on_failure=BootFailure.CRASH,
        # The catalog alone publishes the authorization model; other services only read it. `store_work` is a lock on the
        # database: OpenFGA allows two stores of one name, so replicas starting together could each create one, and the
        # grants written to all but the newest would be lost.
        model_role=Publisher(store_work=store_work(app.state.database), lineage_account=_former_lineage_user(settings)),
    )
    app.state.vendor = make_vendor(
        settings.vending_mode,
        identity=settings.web_identity,
        store_endpoint=settings.vended_store_endpoint,
        ttl_seconds=settings.vending_ttl_seconds,
        encryption=EncryptionAtRest(
            algorithm=settings.s3_server_side_encryption,
            kms_key_id=settings.s3_sse_kms_key_id,
            bucket_key_enabled=settings.s3_sse_bucket_key_enabled,
        ),
        # A base outside the table is readable only when it is on this list. Without it a writer could name another tenant's
        # prefix as a base and read it with their next credential. Never add the external blob bases: every credential
        # would then read every object under them.
        sanctioned_bases=settings.multibase_data_base_list,
    )


def _attach_emitters(app: FastAPI, settings: Settings, *, bus: Bus | None, signing: SigningKeyHolder[SigningKey] | None, commit_ids: CommitIds) -> None:
    """Attach the lineage emitter, the control emitter, the bus they publish on, and the commit feed's state."""

    async def _resolve_project(warehouse_id: str) -> str | None:
        async with app_wire(app, "database", Database).reading() as session:
            return await warehouses.project_of(session, warehouse_id)

    publisher = (
        OwedPublisher(bus, app_wire(app, "database", Database), timeout_seconds=PUBLISH_TIMEOUT_SECONDS, lineage_topic=settings.lineage_topic)
        if bus is not None
        else None
    )
    app.state.lineage_emitter = make_emitter(
        enabled=settings.lineage_emit_enabled,
        publisher=publisher,
        wiring=LineageWiring(
            job_namespace=JOB_NAMESPACE,
            dataset_namespace=settings.lineage_dataset_namespace,
            project_resolver=_resolve_project,
            catalog_impl=settings.impl,
            warehouse_uri=settings.root,
            signing=signing,
            commit_ids=commit_ids,
        ),
    )
    app.state.bus = bus
    app.state.owed_publisher = publisher
    setattr(app.state, commit_events.SEATS_STATE, commit_feed_seats(settings.commit_feed_max_concurrent_pages))
    setattr(app.state, commit_events.VERDICTS_STATE, Verdicts(settings.commit_feed_verdicts_kept))
    commit_events.create_series()
    owed_publisher.create_series()
    commit_authors.create_series()
    committed_files.create_series()
    commit_attempts.create_series(managed_versions.LINEAGE_OPERATION.values())
    app.state.control_emitter = make_catalog_control(
        enabled=settings.control_emit_enabled,
        publisher=publisher,
        sign=control_sign(signing) if signing is not None else None,
    )


def _follow_control_events(app: FastAPI, settings: Settings, bus: Bus | None, *, loops: Supervisor) -> None:
    """Follow the control topic in the background, when control events are on and a bus is configured."""
    if bus is None or not settings.control_emit_enabled:
        return
    create_signature_refused_series()
    loops.keep("catalog-control-lane", partial(bus.follow, CONTROL_STREAM, CONTROL_TOPIC, ControlLane(app, settings).handle))


def _dependencies(app: FastAPI, settings: Settings, bus: Bus | None, *, secrets: SecretStore | None, threads: ThreadSet) -> list[Dependency]:
    """What `/readyz` reports on. Only the object store and OpenFGA are required: no endpoint serves without them.

    An endpoint that needs the database answers its outage itself, and an event waits as a row while the bus is away.
    """
    dependencies = [
        store_dependency(settings.registry_root, settings.storage_options, required=True, threads=threads),
        *openfga_dependency(app, required=True),
        database_dependency(settings, threads=threads, application_name=DATABASE_APPLICATION_NAME),
        *bus_dependency(bus),
    ]
    if secrets is not None:
        dependencies.append(secret_store_dependency(secrets, threads))
    return dependencies


async def _catalog_ready(request: Request) -> Readiness:
    """The readiness the health watch last found. It asks no dependency itself, so a probe never waits on one."""
    state = request.app.state
    health = cast("HealthWatch", state.health)  # Starlette's state is untyped
    return health.readiness(getattr(state, "readiness_facts", None))


_settings = get_settings()
# The order of the layers matters. The path is read first, so that every layer beneath sees the same one. The write limit
# refuses before a body is buffered. A row door's request is passed on outside both that limit and the deadline, since the
# rows pods hold it to their own. The two refusal gates run inside the request's trace, so that their 503 names it. A layer
# that answers without reading the body is an inner one: outside the body limit, its answer would leave open the connection
# of a request that gives its body two lengths.
app = build_service_app(
    title="Lance Namespace REST Catalog",
    version="1.0.0",
    docs_enabled=_settings.docs_enabled,
    audit_enabled=_settings.audit_enabled,
    lifespan=lifespan,
    log=log,
    routers=[api_router],
    ready_check=signing_ready_check(commit_ids_ready_check(_catalog_ready)),
    probes_port=_settings.probes_port,
    request_threads=_settings.request_threads,
    max_body_bytes=_settings.json_body_cap,
    bulk_bodies=BulkBodies(max_bytes=_settings.max_body_bytes, matches=is_bulk_write),
    request_deadline_seconds=_settings.request_deadline_seconds,
    inner_middleware=[
        Middleware(RefusalGate, refuser=maintenance_refusal),
        Middleware(RefusalGate, refuser=unsigned_refusal),
        Middleware(EscapedSlashRefusal),
    ],
    outer_middleware=[
        Middleware(
            WriteConcurrencyLimitMiddleware,
            max_concurrent=_settings.max_concurrent_writes,
            max_bytes=_settings.max_concurrent_write_bytes,
        )
    ],
    undeadlined_middleware=[Middleware(RowDoors)],
    entry_middleware=[Middleware(PathReadingMiddleware)],
)
# Raised to answer a request sent again under an Idempotency-Key that already succeeded, before its endpoint runs.
app.add_exception_handler(idempotency.AnsweredUnderTheKeyError, idempotency.answer_from_the_key)
# Authenticates from the headers, so a caller with no token cannot make the catalog buffer a body.
judge_before_the_body(app, gate=authenticate, judge=judge)
