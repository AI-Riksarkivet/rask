"""Maintenance signs each event it makes as itself.

It writes a run report as a row that the catalog verifies and publishes, and sends a purge's event to the catalog, which
writes the row. A verifier accepts an event only when its signer is also its author. Without its key the service makes no
event and reports itself as not ready.
"""

import logging
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase
from tests.secret_store_double import SecretStoreDouble

from lakehouse.database import Database
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids, dataset_uuids
from lakehouse.events.signing import RefusalReason, SignatureError, SigningKey, parse_published_keys, verify_control_signature, verify_signature
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError, signing_ready_check
from lakehouse.process.lifecycle import mark_started
from lakehouse.process.supervision import Supervisor
from lakehouse.service_app.factory import build_service_app
from maintenance.core.lineage_emit import OwedMaintenanceEmitter
from maintenance.services.purge import ACTOR


#: Maintenance's ServiceAccount: the author of its events, and the identity it signs as.
IDENTITY = "kubernetes~system:serviceaccount:rask:rask-sa-maintenance"
#: The name its key pair is stored under.
KEY_NAME = "rask-sa-maintenance"
#: The uuids the catalog minted for `acme$events` and for `acme`.
UUIDS = DatasetUuids(table_uuid="0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f", namespace_uuid="3f2e1d0c-4b5a-4968-8776-a5b4c3d2e1f0")


class _Published:
    """One identity's public keys, as a verifier reads them."""

    def __init__(self, *keys: str) -> None:
        self._keys = keys

    def published(self, identity: str) -> Sequence[str]:
        return self._keys

    def refresh(self, identity: str) -> Sequence[str]:
        return self._keys


type Boot = Callable[[httpx.Response, httpx.Response], TestClient]


@pytest.fixture
def boot(  # noqa: PLR0913 — the fixtures a started, signing worker stands on
    monkeypatch: pytest.MonkeyPatch,
    secret_store: SecretStoreDouble,
    maintenance_worker_database: PostgresDatabase,
    respx_allows_unused_routes: None,
    moto_url: str,
    tmp_path: Path,
) -> Iterator[Boot]:
    """`boot(seed, keys)` starts what the worker's process starts with, signing on, and answers a client for its probes."""
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    env = {
        "MAINTENANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "MAINTENANCE_S3_STS_ENDPOINT": moto_url,
        "RASK_SIGNING_IDENTITY": IDENTITY,
        "MAINTENANCE_CATALOG_SERVICE_IDENTITY": IDENTITY,
        "MAINTENANCE_LINEAGE_EMIT_ENABLED": "true",
        "MAINTENANCE_CONTROL_EMIT_ENABLED": "true",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    from maintenance import runtime
    from maintenance.core.config import get_settings

    get_settings.cache_clear()

    @asynccontextmanager
    async def _started(app: FastAPI) -> AsyncGenerator[None]:
        async with (
            Supervisor() as loops,
            runtime.standing(app, get_settings(), loops) as stands,
            runtime.collaborators(app, get_settings(), loops, secrets=stands.secrets, database=stands.database) as held,
        ):
            app.state.held = held
            mark_started(app)
            yield

    worker = build_service_app(
        title="maintenance worker",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_started,
        log=logging.getLogger(__name__),
        ready_check=signing_ready_check(),
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    with ExitStack() as stack:

        def _boot(seed: httpx.Response, keys: httpx.Response) -> TestClient:
            secret_store.hold(f"signing-key-{KEY_NAME}", seed)
            secret_store.hold(f"signing-public-{KEY_NAME}", keys)
            return stack.enter_context(TestClient(worker))

        yield _boot
    get_settings.cache_clear()


def _emit(client: TestClient, kind: str) -> None:
    """Emits through the worker's own emitter, on the loop it was built on."""
    lineage = app_of(client).state.held.lineage
    portal = client.portal
    assert portal is not None, "the client was never entered, so the service's lifespan did not run"
    if kind == "failure":
        portal.call(lambda: lineage.emit_maintenance_failed(table_id="acme$events", error="maintain: failed", uuids=UUIDS))
    else:
        portal.call(lambda: lineage.emit_maintenance(table_id="acme$events", uuids=UUIDS))


def _purge_event(client: TestClient) -> dict[str, Any]:
    """The event of a purge, as the worker sends it to the catalog with the request that ends the trash record."""
    purged = CatalogControlEvent(
        action="table_purged",
        object_type="table",
        object_id="table:acme$events",
        object_uuid=UUIDS.table_uuid,
        namespace_uuid=UUIDS.namespace_uuid,
        actor=ACTOR,
        extra={"expires_at": "2026-07-13T12:00:00+00:00", "bytes_deleted": 0},
    )
    return app_of(client).state.held.control.signed(purged)


def _owed(database: PostgresDatabase) -> list[tuple[str, str, dict[str, Any]]]:
    """Every event waiting to be published, oldest first: its topic, its state and the event."""
    with psycopg.connect(database.url) as connection:
        rows = connection.execute("SELECT topic, state, body FROM rask.events_owed ORDER BY seq").fetchall()
    return [(topic, state, CloudEvent.model_validate_json(body).data) for topic, state, body in rows]


def _signed(event: dict[str, Any], public: str) -> tuple[str, str, str, DatasetUuids] | RefusalReason:
    """What a verifier that holds the service's public key reads from an event: who signed it, whom it names, what happened
    and to which uuids. Otherwise, why it refuses the event."""
    source = _Published(public)
    try:
        if "run" in event:
            verified = verify_signature(event, source=source, signers=frozenset({IDENTITY}), delegators=frozenset())
            return verified.identity, event["run"]["facets"]["rask_author"]["sub"], event["eventType"], dataset_uuids(event["outputs"][0])
        verified = verify_control_signature(event, source=source, signers=frozenset({IDENTITY}), delegators=frozenset())
    except SignatureError as exc:
        return exc.reason
    return verified.identity, event["actor"], event["action"], DatasetUuids(table_uuid=event["object_uuid"], namespace_uuid=event["namespace_uuid"])


@pytest.mark.parametrize(
    ("kind", "signed"),
    [
        pytest.param("expiry", (IDENTITY, IDENTITY, "COMPLETE", UUIDS), id="an-expiry"),
        pytest.param("failure", (IDENTITY, IDENTITY, "FAIL", UUIDS), id="a-failure"),
    ],
)
def test_every_run_report_is_owed_authored_and_signed_as_the_service(
    boot: Boot, maintenance_worker_database: PostgresDatabase, event_signer: Any, kind: str, signed: tuple[str, str, str, DatasetUuids]
) -> None:
    pair = event_signer(IDENTITY)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}))

    _emit(client, kind)

    owed = _owed(maintenance_worker_database)
    assert [(topic, state) for topic, state, _ in owed] == [("lineage", "owed")], "no row holds the event"
    assert _signed(owed[0][2], pair.public) == signed


def test_a_purges_event_is_signed_as_the_service(boot: Boot, event_signer: Any) -> None:
    pair = event_signer(IDENTITY)
    client = boot(SecretStoreDouble.held({"seed": pair.seed}), SecretStoreDouble.held({"keys": pair.public}))

    event = _purge_event(client)

    assert _signed(event, pair.public) == (IDENTITY, ACTOR, "table_purged", UUIDS)


def test_a_maintenance_without_its_key_emits_nothing_and_is_not_ready(boot: Boot, maintenance_worker_database: PostgresDatabase) -> None:
    client = boot(httpx.Response(500), httpx.Response(404))

    _emit(client, "failure")
    with pytest.raises(SigningKeyUnavailableError):
        _purge_event(client)
    readiness = client.get("/readyz")

    assert _owed(maintenance_worker_database) == [], "a signer without its key wrote an event"
    assert (readiness.status_code, sorted(readiness.json()["components"])) == (503, ["signing"])


def test_an_emitter_refuses_a_key_for_an_identity_it_does_not_stamp_as_its_author(secret_session: SecretStore, maintenance_database: Database) -> None:
    holder = SigningKeyHolder(secrets=secret_session, identity=IDENTITY, load_key=SigningKey.from_seed, parse_published=parse_published_keys)

    with pytest.raises(ValueError, match="signer that is not its event's author"):
        OwedMaintenanceEmitter(
            maintenance_database,
            job_namespace="lance",
            dataset_namespace="lance-namespace://localhost/api/catalog",
            author="service-someone-else",
            signing=holder,
        )


@pytest.mark.asyncio
async def test_the_process_closes_the_client_it_asked_the_catalogs_doors_with(boot: Boot) -> None:
    from maintenance import runtime
    from maintenance.core.config import get_settings
    from maintenance.services import credentials

    async with Supervisor() as loops, runtime.standing(FastAPI(), get_settings(), loops):
        asked_with = credentials.door_client()

    assert asked_with.is_closed
    assert credentials.door_client() is not asked_with, "a process that stands again asks with a client that is open"
    credentials.close_door_client()
