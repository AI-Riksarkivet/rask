"""Lance Namespace REST Catalog — FastAPI application entry.

A Python/FastAPI adapter exposing the full Lance Namespace REST API (spec.yaml)
over a native ``lance.namespace`` backend (``DirectoryNamespace`` on the object store by
default), with the pylance data plane filling operations the backend stubs.
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import partial
from typing import Final, Literal, get_args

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
from catalog.api.path_reading import PathReadingMiddleware
from catalog.api.refusal_gate import RefusalGate
from catalog.api.security import authenticate, judge
from catalog.api.signing_gate import commit_ids_ready_check, unsigned_refusal
from catalog.api.timers import start_timers
from catalog.api.v1.endpoints import commit_events
from catalog.api.v1.router import api_router
from catalog.core.commit_ids import STATE as COMMIT_IDS_STATE
from catalog.core.commit_ids import CommitIdKeyHolder, CommitIds, make_commit_ids
from catalog.core.config import DATABASE_APPLICATION_NAME, CatalogReadBounds, Settings, get_settings
from catalog.core.control_signing import control_sign
from catalog.core.namespace import NamespaceConnections
from catalog.core.schema import require_schema
from catalog.core.vending import EncryptionAtRest, make_vendor
from catalog.services import owed_publisher, warehouses
from catalog.services.owed_control import make_catalog_control
from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import OwedPublisher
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
from lakehouse.schemas.health import Readiness
from lakehouse.service_app.body_limit import BulkBodies
from lakehouse.service_app.factory import build_service_app
from lakehouse.storage.conditional_records import RecordChangedError
from lakehouse.storage.objectfs import store_dependency
from lakehouse.storage.outage import reads_as_store_outage
from lakehouse.storage.store_session import require_env_pair, start_store_session


log = logging.getLogger(__name__)

#: The backoff of the estate warehouse's boot task: doubling from the first delay, capped at the second.
_ESTATE_RETRY_FIRST_SECONDS = 1.0
_ESTATE_RETRY_MAX_SECONDS = 60.0
#: What the boot task reads as an OUTAGE by type alone, a dependency that did not answer: a store credential not yet
#: confirmed and a store that did not take the connection are ``ServiceUnavailableError``
#: (`StoreCredentialUnavailableError`, `namespace._connected`); a record another replica changed
#: meanwhile is ``RecordChangedError``; a socket refused or timed out is Python's ``ConnectionError`` or ``TimeoutError``.
#: Any other failure is an outage only where it SAYS the store did not answer (`reads_as_store_outage`: no response, a
#: 5xx or a 429, in the native backend's, pylance's, pyarrow's or botocore's words, read through ``__cause__`` where a
#: seam re-raised the client's error), and otherwise a FAULT: a store that answered 403 or 404 (a refused or expired
#: credential, a missing bucket), a record no reader can parse, a defect. The kind is told only on the log line and the
#: counter, never in what the task does, so an operator pages on a fault sooner than on a dependency still starting.
_OUTAGE_TYPES: Final = (ServiceUnavailableError, RecordChangedError, ConnectionError, TimeoutError)
#: How much of a failure's text a log line carries, as the catalog's other failure lines do.
_ERROR_TEXT_CHARS: Final = 300

_failed_tries = metrics.get_meter("lance.catalog").create_counter(
    "catalog.estate_warehouse.failed",
    unit="{try}",
    description="Failed tries of the catalog's estate-warehouse boot task (the estate warehouse's row in the root), each "
    "retried, by kind: `outage` (the store did not answer) or `fault` (anything else: an answer refusing the call, a "
    "record no reader can parse, a defect).",
)
#: The kind of a failed try, each a series of `catalog.estate_warehouse.failed`.
type _TryFailure = Literal["outage", "fault"]

#: The chart names each of the release's own ServiceAccounts `<release>-sa-<component>` in the release's namespace
#: (`lance.saName`): the catalog's ends in the first, and the lineage service the lakehouse does not run ran as the
#: second.
_CATALOG_ACCOUNT: Final = "-sa-catalog"
_LINEAGE_ACCOUNT: Final = "-sa-lineage"


def _former_lineage_user(settings: Settings) -> str | None:
    """The OpenFGA user the release's former lineage service ran as, named beside the catalog's own account in
    `LANCE_OWN_ACCOUNTS`, or `None` where that list names no catalog account: what the tuple migrations take its
    `decider` from (`tuple_migrations.MigrationInputs`)."""
    for account in settings.own_accounts:
        if account.endswith(_CATALOG_ACCOUNT):
            return fga_ids.user_object(account.removesuffix(_CATALOG_ACCOUNT) + _LINEAGE_ACCOUNT)
    return None


def _failure_kind(exc: Exception) -> _TryFailure:
    """Whether a failed try of the boot task met a dependency that did not answer, or a fault no wait clears."""
    if isinstance(exc, _OUTAGE_TYPES) or reads_as_store_outage(exc):
        return "outage"
    return "fault"


class _FailedTries:
    """What the estate warehouse's boot task does with each failed try before it waits for the next: count it by kind,
    and log it, with the traceback on the first failure and on each change of type or kind, so a task held for hours
    repeats one line a minute, not one traceback a minute."""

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
    """Keep the estate warehouse's row, retrying every failed try until it holds (ADR 0203).

    Raises:
        InternalError: The lifespan wired no settings or no connections.
    """
    # A wire the lifespan did not set is no failure a retry outlasts: read once, it ends the task, and the supervisor the
    # process (`app_wire`).
    settings = app_wire(app, "settings", Settings)
    connections = app_wire(app, "connections", NamespaceConnections)
    for kind in get_args(_TryFailure.__value__):
        # Each kind's series exists at 0 from the task's start, so the first failed try is an increase a rule reads.
        _failed_tries.add(0, {"lance.catalog.kind": kind})

    async def ensure() -> None:
        # Every name served from the estate's own root begins with the estate warehouse's id ([[LH-593]]). Idempotent.
        namespace = await run_in_threadpool(connections.connection, settings)
        await run_in_threadpool(warehouses.ensure_catalog_row, namespace, settings.estate_warehouse)

    # THE TASK HOLDS on every failure of converging and never ends the replica, which is Ready and serving and whose
    # readiness does not wait on it: ending it would take away a serving replica, and for a fault every replica meets,
    # every replica and the policy door that repairs it. What is no ``Exception`` (a request to stop, a native panic) is
    # not retried, and ends the task.
    holding = AsyncRetrying(
        retry=retry_if_exception_type(Exception),
        wait=wait_exponential(multiplier=_ESTATE_RETRY_FIRST_SECONDS, max=_ESTATE_RETRY_MAX_SECONDS),
        stop=stop_never,
        before_sleep=_FailedTries(),
    )
    await holding(ensure)


async def _backfill_warehouse_grants(app: FastAPI) -> None:
    """Run the warehouse-grant backfill, reporting rather than raising. See its call site for why."""
    from catalog.api.warehouse_grant_backfill import backfill

    try:
        seen, written, failures = await backfill(
            app_wire(app, "settings", Settings), app_wire(app, "fga", OpenFgaClient, none_is_off=True), database=app_wire(app, "database", Database)
        )
    except Exception as exc:
        log.warning("warehouse_grant_backfill_error", extra={"error": str(exc)}, exc_info=exc)
        return
    if seen:
        log.info("warehouse_grant_backfill_done", extra={"warehouses": seen, "tuples": written, "failures": len(failures)})


def bound_lance_scans(settings: CatalogReadBounds) -> None:
    """Give every scan this process builds the catalog's bounds, unless the operator set Lance's own variable ([[LH-247]]).

    `/query` and `analyze_plan` are served by the native backend, which builds its scanner in Rust from
    the spec request, so no scanner option reaches it from Python; Lance's process defaults are the one
    lever that bounds those scans and the change feed's alike, and they are read when a scan is built,
    so setting them here, before the app serves, bounds every one. ``LANCE_DEFAULT_IO_BUFFER_SIZE`` is
    documented (pylance 12.0.0 `ScannerBuilder.io_buffer_size`). ``LANCE_DEFAULT_BATCH_SIZE`` and
    ``LANCE_DEFAULT_FRAGMENT_READAHEAD`` are NOT in `lance_docs/` or pylance's docstrings: they are
    named in the 12.0.0 binary and their effect was measured, so a pylance upgrade re-measures them.

    MEASURED on pylance 12.0.0 from outside a one-CPU catalog process over a moto store, tables of
    1024-dim float32 vectors, a 524,288 kB limit, Lance's defaults against these three:

        change feed, 164 MB table                       597,224 kB  ->  361,572 kB
        unindexed vector /query k<=2048, 164 MB table   627,404 kB  ->  440,648 kB
        unindexed k=10 vector /query, 492 MB table      824,824 kB  ->  466,296 kB (IO buffer alone)

    The last row is why the bound cannot be a cap on `k` alone: a flat vector search reads the whole
    vector column whatever `k` is.
    """
    os.environ.setdefault("LANCE_DEFAULT_IO_BUFFER_SIZE", str(settings.scan_io_buffer_mb << 20))
    os.environ.setdefault("LANCE_DEFAULT_BATCH_SIZE", str(settings.scan_batch_rows))
    os.environ.setdefault("LANCE_DEFAULT_FRAGMENT_READAHEAD", "1")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = get_settings()
    app.state.settings = settings
    mark_starting(app)
    # Q17-6 / §F2-2: the CODE default is anonymous and the chart flips it on, so a catalog started
    # any other way serves every route to anyone who can reach the port. Refused on the AMBIGUITY —
    # an operator declares which they meant. See `assert_authentication_configured`.
    assert_authentication_configured(
        oidc_enabled=settings.oidc_enabled,
        insecure_allow_unauthenticated=settings.insecure_allow_unauthenticated,
    )
    register_lance_metrics()  # Lance-native IO metrics onto the global MeterProvider
    bound_lance_scans(settings)
    # EVERYTHING ACQUIRED BELOW IS RELEASED BY THIS STACK, in reverse, whether the start completes or fails part-way
    # (ADR 0203), so a start that fails after the store session or the bus session is opened leaves neither open.
    async with AsyncExitStack() as stack:
        # Every background loop and task this process runs is supervised here: one that ends unasked ends the process.
        loops = await stack.enter_async_context(Supervisor())
        await _build(app, settings, stack=stack, loops=loops)
        # Registered last, so run FIRST: every background loop and task is stopped while the clients it uses are open.
        stack.push_async_callback(loops.stop)
        mark_started(app)
        try:
            yield
        finally:
            mark_draining(app)


async def _build(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> None:
    """Build what the catalog serves with onto ``app.state``, each piece's release pushed onto ``stack`` as it is built,
    and its background loops and tasks started on ``loops``."""
    await _open_the_database(app, settings, stack=stack)
    secrets, namespace = await _open_the_store(app, settings, stack=stack, loops=loops)
    # THE THREADS A DOOR'S WAIT FOR A COMMIT TURN READS THE TURN RECORD ON ([[LH-259]]): a set of their own, so a burst of
    # writers waiting for one table holds no request thread and queues none of this process's own work behind the read
    # they share. Built per start and ended with it (`catalog.api.dependencies.get_turn_reads`).
    app.state.turn_reads = ThreadSet("commit-turn-reads")
    stack.push_async_callback(run_in_threadpool, app.state.turn_reads.close)
    await _attach_authorization_and_vending(app, settings, stack=stack, loops=loops)
    # THIS PROCESS'S ONE CONNECTION TO THE BUS ([[XC-199]]), as the catalog's own bus user, which both emitters and the
    # relay of events owed publish on (`lakehouse.events.bus`). A loop of `loops` connects it behind the start and keeps it,
    # so the catalog serves, and keeps what it announces, while the bus is away. Entered before everything that publishes, so
    # it is drained after them. None for a stack the chart names no bus.
    bus = await stack.enter_async_context(bus_session(loops, settings.bus))

    signing = make_signing_holder(secrets=secrets, identity=settings.signing_identity, load_key=SigningKey.from_seed, parse_published=parse_published_keys)
    attach_signing(app, signing)
    # The reader the relay and the control lane verify with, built per start and before either can ask for it.
    attach_published_keys(app, secrets)
    attach_filings_resume(app)
    # THE KEY EVERY COMMIT'S RUN ID IS DERIVED UNDER ([[LH-497]]): read from the store like the signing seed, or the empty
    # key for a stack with no store. Published for the gate, the readiness check and the reconciler.
    commit_ids = make_commit_ids(secrets)
    setattr(app.state, COMMIT_IDS_STATE, commit_ids)
    _attach_emitters(app, settings, bus=bus, signing=signing, commit_ids=commit_ids)
    # RESOLVED LAST, so the probes and the app are up whether or not the key resolved: a catalog that is waiting for
    # its key reports itself not ready and heals in place when the key is published, and a write it has already
    # committed is never failed by an emit that cannot be signed; that emit is withheld, lineage and control alike.
    if signing is not None:
        await signing.start(loops)
        stack.push_async_callback(signing.stop)
    if isinstance(commit_ids, CommitIdKeyHolder):
        await commit_ids.start(loops)
        stack.push_async_callback(commit_ids.stop)
    # Re-assert the warehouse grants over warehouses that already exist. BACKGROUND and non-fatal, and
    # both of those are the design rather than caution:
    #
    #   * The grants are written ONCE, at warehouse-create, from `LANCE_FGA_MAINTAINERS` — a value that
    #     CHANGES. Adding a subject extends the list and every older warehouse is missing it, so that
    #     subject is refused on every existing tenant, in a log nobody watches.
    #   * A hook Job would need a store identity and an OpenFGA writer's token of its own, for one
    #     registry read and one write this process already holds both for, so the work belongs here.
    #   * NOT awaited, so a slow or unreachable OpenFGA cannot delay readiness, and NOT fatal, because
    #     a grant that could not be re-asserted must not take the catalog down — it leaves the estate
    #     exactly as it was, which is the state this repairs, not a worse one.
    #   * Per-replica repetition is harmless: every write is idempotent (`write_tuples` retries
    #     one-by-one past a duplicate), so replicas racing land the same tuples.
    loops.start("warehouse-grant-backfill", partial(_backfill_warehouse_grants, app))
    # The estate's own warehouse row, in the background for the backfill's reasons: a slow store must not delay this
    # catalog's readiness. A name under the estate's warehouse is absent until the row is there.
    loops.start("estate-warehouse", partial(_ensure_estate_warehouse, app))
    _follow_control_events(app, settings, bus, loops=loops)
    # What `/readyz` answers, read in the background so the probe never waits on a dependency or a request thread
    # (`lakehouse.process.health`, ADR 0203). The store and OpenFGA gate: no door serves without them. The bus is reported
    # only, since every announcement it carries is owed as a row first, and so is the database: only the doors that
    # read a governance record need it, and each answers its outage itself (ADR 0230 §12). The namespace this catalog
    # serves is a fact read once here: a backend that cannot answer `namespace_id()` is no readiness fault, and per-request
    # resolution surfaces that as a domain error.
    with suppress(LanceNamespaceError):
        app.state.readiness_facts = {"namespace": str(namespace.namespace_id())}
    app.state.health = HealthWatch(_dependencies(app, settings, bus, secrets=secrets, threads=loops.threads))
    app.state.health.watch(loops)
    # THE CATALOG'S FIXED TIMERS ([[XC-199]]), started last, once everything a tick works with is on `app.state`: the
    # relay of events owed, the erasure release, the commit reconcile, the manifest reclaim and the
    # declaration converge, each a loop of `loops` on the period git gives it, each window claimed on the catalog's
    # database so a tick runs once a window, on one replica at a time, whatever the replica count (`catalog.api.timers`).
    start_timers(app, settings, loops)


async def _open_the_database(app: FastAPI, settings: Settings, *, stack: AsyncExitStack) -> None:
    """Open the catalog's database first, and refuse to start against a schema this image was not built for.

    Raises:
        SchemaMismatchError: The schema is behind this image's revision, or at one it does not know.
        ServiceUnavailableError: The database did not answer.
    """
    database = open_database(settings, application_name=DATABASE_APPLICATION_NAME)
    stack.push_async_callback(database.dispose)
    # The pod's init step waited for this revision already; checked again here, so a catalog started any other way
    # serves no request against a schema its code is not right for.
    await require_schema(database)
    app.state.database = database


async def _open_the_store(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> tuple[SecretStore | None, LanceNamespace]:
    """Log in to the secret store, start the store session and open the namespace this catalog serves; the session with
    the secret store (``None`` for a stack with none) and the namespace."""
    # THE CATALOG LOGS IN TO ITS SECRET STORE ITSELF ([[XC-199]]), before anything below reads a secret, and refuses to
    # start when the store never admits it, whichever secrets it goes on to read. A loop of `loops` then logs in again
    # once half the store token's lease is used, or as soon as the store no longer honours it. Nothing for a stack with
    # no secret store.
    secrets = await stack.enter_async_context(secret_store_session(loops))
    # THE CATALOG HOLDS NO STORE KEY ([[XC-083]], ADR 0170). Its identity is the ServiceAccount token its pod projects
    # for the store's audience, exchanged here for a session (`AssumeRoleWithWebIdentity`), waiting out a store or a
    # provisioning hook still starting, and the boot FAILS CLOSED if none is issued; a background loop exchanges again
    # once half the session's life is used, so every request signs with an unexpired session and no restart is ever
    # needed. Every `storage_options()` read peeks at what that loop holds, and nothing built here keeps a credential of
    # its own: the connections are keyed on it, the judge reads it at each use, and the emitters take
    # `storage_options` as a callable. With no token (the offline and Dagger lanes) the environment's pair signs.
    store_session = await start_store_session(settings.web_identity, session_name="catalog", duration_seconds=settings.s3_session_seconds, loops=loops)
    if store_session is None:
        # A ValueError when the environment's key pair may not sign.
        require_env_pair(settings, prefix="LANCE")
    else:
        stack.push_async_callback(store_session.stop)
    app.state.store_session = store_session
    app.state.connections = NamespaceConnections()
    namespace = app.state.connections.connection(settings)  # fail fast if storage misconfigured
    # The estate's own warehouse row before the first request is served: every name on the estate's root begins with
    # it, and the estate-warehouse loop below writes it only once its task first runs. A store that is still starting
    # is that loop's to retry, and must not fail this boot.
    try:
        await run_in_threadpool(warehouses.ensure_catalog_row, namespace, settings.estate_warehouse)
    except Exception as exc:  # noqa: BLE001 — retried by the loop below
        log.warning("estate_warehouse_row_deferred", extra={"error": str(exc)})
    return secrets, namespace


async def _attach_authorization_and_vending(app: FastAPI, settings: Settings, *, stack: AsyncExitStack, loops: Supervisor) -> None:
    """Attach the authorization plane and the credential vendor, each release pushed onto ``stack``."""
    # `BootFailure.CRASH` KEEPS THIS SERVICE'S POSTURE: neither construction was wrapped in a `try`, so a
    # failed build has always crashed the pod. The catalog is the estate's authorization SOURCE — it
    # writes the grants every other service reads — so a boot that cannot reach OpenFGA must be
    # visible as a CrashLoopBackOff, not as a fleet of ready pods answering 503 to everyone.
    stack.push_async_callback(fga_dispose, app)
    await attach_auth(
        app,
        settings,
        service="catalog",
        loops=loops,
        on_failure=BootFailure.CRASH,
        # THE ESTATE'S ONE PUBLISHER OF THE AUTHORIZATION MODEL. Every other service resolves what
        # this one wrote; `build_fga_client` defaults to the read-only half for that reason.
        # The catalog is the publisher because it owns the governed plane the model describes, it
        # is `BootFailure.CRASH` so a failure to build is a refusal to serve rather than an open door,
        # and its declaration converge writes the estate's first tuples against its objects.
        # EVERY REPLICA BOOTS AS THE PUBLISHER, and OpenFGA keeps no store name unique, so replicas starting together
        # against an OpenFGA with no store would each create one, and the grants written to all but the newest would be
        # read by no one after a restart. The database opened above orders the creation across them.
        model_role=Publisher(store_work=store_work(app.state.database), lineage_account=_former_lineage_user(settings)),
    )
    # Credential vending (data plane): turn an authorized (table location, tier) into the scoped
    # storage_options a client uses to reach object storage DIRECTLY. mode_b (default) vends nothing —
    # clients use the server-mediated Arrow-IPC endpoints; web_identity exchanges the catalog's own token for a
    # session narrowed to the table and tier by an inline session policy. Built once from config (see core/vending.py).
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
        # THE OPERATOR'S allowlist of legitimate foreign DATA bases. A manifest-declared base outside the
        # table's own vended scope is granted READ only if it is on it; without that, a writer on one table
        # could declare a base naming another tenant's prefix and read it with their next credential. The
        # external blob bases are not on it ([[LH-209]]): they are pointer bases the blob door serves, and
        # granting one would hand every vend every object under it. Empty by default.
        sanctioned_bases=settings.multibase_data_base_list,
    )


def _attach_emitters(app: FastAPI, settings: Settings, *, bus: Bus | None, signing: SigningKeyHolder[SigningKey] | None, commit_ids: CommitIds) -> None:
    """Attach the lineage emitter, the bus and the control emitter, each publishing on ``bus`` and signing with ``signing``."""

    # WHICH TENANT a write belongs to, for the emitted `rask_lance.project` facet — WATCH targeting's only
    # key. Without it a notifier skips the watcher loop entirely and every catalog write in the
    # estate reaches its author and nobody else.
    #
    # A name's project is its warehouse's, one read of its row. Best-effort by construction: `project_for` swallows a
    # failure and degrades to `None`.
    async def _resolve_project(warehouse_id: str) -> str | None:
        async with app_wire(app, "database", Database).reading() as session:
            return await warehouses.project_of(session, warehouse_id)

    # Each event the catalog owes the bus is a row its door publishes once its transaction commits, a write's announcement
    # and a filed lineage marker among them; with no bus the relay holds them.
    publisher = (
        OwedPublisher(bus, app_wire(app, "database", Database), timeout_seconds=settings.publish_timeout_seconds, lineage_topic=settings.lineage_topic)
        if bus is not None
        else None
    )
    app.state.lineage_emitter = make_emitter(
        enabled=settings.lineage_emit_enabled,
        publisher=publisher,
        wiring=LineageWiring(
            job_namespace=settings.lineage_job_namespace,
            dataset_namespace=settings.lineage_dataset_namespace,
            project_resolver=_resolve_project,
            # The catalog's self-description for the standard `catalog` facet ([[LIN-002]]): the Lance
            # Namespace implementation it is reached through, and where the data it governs physically
            # lives. Both are read from the SAME settings the catalog serves from, so the facet cannot
            # describe a catalog other than the one answering.
            catalog_impl=settings.impl,
            warehouse_uri=settings.root,
            # THIS CATALOG'S OWN SIGNING KEY ([[LH-064]]), or None for an estate with no store or no identity. The holder
            # is built here and started with the app below: an emitter never reaches for the store itself.
            signing=signing,
            commit_ids=commit_ids,
        ),
    )
    # Control-plane change-events (opt-in): each is a row the catalog owes the bus, written with the change it announces
    # where that change is a row, and published on the same connection, from whose stream the poll endpoint reads; the
    # off state owes and publishes nothing. The connection itself is published for callers that are not the emitter: the
    # relay of events owed publishes each row verbatim, never a re-serialization of the model, so it cannot go through
    # `control_emitter`. `None` when the chart names this process no bus.
    app.state.bus = bus
    app.state.owed_publisher = publisher
    # The commit feed's seats and verdicts are this replica's own, and its and the provenance write's paging series start at 0.
    setattr(app.state, commit_events.SEATS_STATE, commit_feed_seats(settings.commit_feed_max_concurrent_pages))
    setattr(app.state, commit_events.VERDICTS_STATE, Verdicts(settings.commit_feed_verdicts_kept))
    commit_events.create_series()
    owed_publisher.create_series()
    app.state.control_emitter = make_catalog_control(
        enabled=settings.control_emit_enabled,
        publisher=publisher,
        # SIGNED AS THIS CATALOG ([[XC-078]]), with the holder the lineage emitter signs with, for the person each event
        # names, BEFORE its row is written; None for a catalog with no store or no identity. An event owed with its change
        # that it cannot sign fails that change's transaction; one emitted after its change is withheld and counted. The
        # relay signs nothing: it delivers only rows that verify as signed by the identity of the holder `attach_signing`
        # above published, against the keys that identity publishes.
        sign=control_sign(signing) if signing is not None else None,
    )


def _follow_control_events(app: FastAPI, settings: Settings, bus: Bus | None, *, loops: Supervisor) -> None:
    """Follow the control topic on a loop of ``loops``, judging and counting each event, where control eventing is on
    (`catalog.api.control_lane`): the lane runs under the emitter's own gate, so a control-off deployment follows
    nothing. Stopped with the other loops."""
    if bus is None or not settings.control_emit_enabled:
        return
    create_signature_refused_series()
    loops.keep("catalog-control-lane", partial(bus.follow, CONTROL_STREAM, CONTROL_TOPIC, ControlLane(app, settings).handle))


def _dependencies(app: FastAPI, settings: Settings, bus: Bus | None, *, secrets: SecretStore | None, threads: ThreadSet) -> list[Dependency]:
    """What the catalog reads to know it can serve: its store under its own session (the control root's listing), OpenFGA
    under its own credential, its database, the bus where the chart names one, and ``secrets``, the secret store its keys
    are read from. The blocking reads run on ``threads``, the process's own."""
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
    """The verdicts the health watch keeps, with the namespace this catalog serves; never a read of its own."""
    state = request.app.state
    return state.health.readiness(getattr(state, "readiness_facts", None))


_settings = get_settings()
# THE SHARED LANCE-PLANE ASSEMBLY (docs/adr/0047-the-python-estate-audit-2026-08-07-2026-09-05.md "The Python estate audit" DUP-12). Logging before the app exists, the docs
# gate, the handler pair in the order that makes it work, one trace per request, every layer a request passes, and the
# probes — see `lakehouse.service_app.factory` for what each is for and what a copy of it got wrong.
#
# The read-only gate (`maintenance_refusal`, which refuses nothing unless LANCE_MAINTENANCE_READ_ONLY=true) and the signing
# gate (`unsigned_refusal`, the writes a catalog without its signing key refuses) go in as `inner_middleware`, inside
# the request's trace, so their 503 names the trace (the problem body's `instance`) an operator correlates the refusal with.
#
# The OUTER layers, in order: the write shed answers 429 once the concurrent-write cap is reached, when a write begins
# to read its body and before a byte of it is buffered, so shedding relieves memory pressure rather than adding to it;
# the path reading, outermost of the two, reads the request's path as the client spelled its names, its public prefix
# stripped and a bare `+` read as a space ([[LH-526]]), so every layer beneath reads one path.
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
    # A body over its route's cap is refused 413 before it is buffered (`lakehouse.service_app.body_limit`): the bulk
    # Arrow writes at the Arrow-IPC OOM guard's ceiling, every other route at the JSON cap.
    max_body_bytes=_settings.json_body_cap,
    bulk_bodies=BulkBodies(max_bytes=_settings.max_body_bytes, matches=is_bulk_write),
    request_deadline_seconds=_settings.request_deadline_seconds,
    inner_middleware=[Middleware(RefusalGate, refuser=maintenance_refusal), Middleware(RefusalGate, refuser=unsigned_refusal)],
    outer_middleware=[Middleware(WriteConcurrencyLimitMiddleware, max_concurrent=_settings.max_concurrent_writes), Middleware(PathReadingMiddleware)],
)
# A keyed resend whose key answered a success is answered it by the router's authorization, before its door runs.
app.add_exception_handler(idempotency.AnsweredUnderTheKeyError, idempotency.answer_from_the_key)
# Every door that authenticates its caller does so from the request's headers before its body is read
# (`lakehouse.governed.admission`): a caller with no token is refused before a byte is buffered, and never takes a write seat.
judge_before_the_body(app, gate=authenticate, judge=judge)
