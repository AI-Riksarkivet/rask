"""The real catalog and maintenance's worker over one control root on moto, for a test whose claim crosses the two."""

import json
import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from catalog.core.config import get_settings as catalog_settings
from catalog.services.owed_lineage import BusEmitter, LineageWiring
from catalog.services.owed_publisher import OwedPublisher
from lakehouse.events.control_emit import ControlEmitter, NoopControlEmitter
from lakehouse.process.supervision import Supervisor
from lakehouse.storage.client import S3Client
from maintenance.core.config import get_settings as maintenance_settings
from maintenance.runtime import standing
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.catalog_settings import governed_settings
from tests.governed_catalog import GovernedCatalog, StoreTuples
from tests.integration.openfga_grants import TupleStore, act_as


@asynccontextmanager
async def _standing(app: FastAPI) -> AsyncGenerator[None]:
    """Hold what maintenance's worker starts before it takes a task, with its database pool on `app.state.database`."""
    async with Supervisor() as loops, standing(app, maintenance_settings(), loops) as stood:
        app.state.database = stood.database
        yield
        await loops.stop()


class TwoServices:
    """The catalog's client, a client on maintenance's loop, the OpenFGA store, and an S3 client on the object store."""

    def __init__(self, catalog: TestClient, maintenance: TestClient, store: TupleStore | StoreTuples, s3: S3Client) -> None:
        self.catalog = catalog
        self.maintenance = maintenance
        self.store = store
        self.s3 = s3


@contextmanager
def catalog_and_maintenance(
    moto_url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    env: dict[str, str],
    catalog_control: Any = None,  # noqa: ANN401 — the catalog app's ControlEmitter, as the test captures it
    openfga_store: Any = None,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any = None,  # noqa: ANN401 — the root conftest's DexIssuer
) -> Generator[TwoServices]:
    """The catalog and maintenance over a fresh control bucket, every request signed in as alice.

    Maintenance calls the catalog's doors, so the test routes them to this catalog (`maintenance_vend_doors.catalog_doors`).

    Args:
        env: Settings over the ones both services share.
        catalog_control: Replaces the catalog's control emitter.
        openfga_store: A real store to decide on, given together with `dex_issuer`; alice then holds the estate's
            `admin`, `reclaimer` and `reconciler`. Without them every check is allowed (`openfga_grants.TupleStore`).
    """
    governed_env: dict[str, str] = {}
    if openfga_store is not None:
        governed_env = {
            "RASK_OIDC_ENABLED": "true",
            "RASK_OIDC_ISSUER": dex_issuer.issuer,
            "RASK_OIDC_AUDIENCE": "lance-catalog",
            "RASK_OIDC_ALLOW_INSECURE": "true",
            "RASK_OIDC_IDP_ID": GovernedCatalog.IDP,
            "RASK_OIDC_CONNECTORS": json.dumps({GovernedCatalog.CONNECTOR: GovernedCatalog.IDP}),
            "RASK_FGA_ENABLED": "true",
            "RASK_FGA_API_URL": openfga_store.url,
            "RASK_FGA_STORE_ID": openfga_store.store_id,
        }
        alice = f"user:{GovernedCatalog.IDP}~alice"
        openfga_store.write(*((alice, rung, "estate:rask") for rung in ("admin", "reclaimer", "reconciler")))
    bucket = f"two-{uuid.uuid4().hex[:10]}"
    s3: S3Client = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.create_bucket(Bucket=bucket)
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "MAINTENANCE_S3_ENDPOINT": moto_url,
        "MAINTENANCE_S3_ACCESS_KEY_ID": "test",
        "MAINTENANCE_S3_SECRET_ACCESS_KEY": "test",
        "MAINTENANCE_S3_BUCKET": bucket,
        "MAINTENANCE_CONTROL_ROOT": f"s3://{bucket}",
        **governed_env,
        **env,
    }.items():
        monkeypatch.setenv(key, value)
    catalog_settings.cache_clear()
    maintenance_settings.cache_clear()
    from catalog.main import app as catalog_app

    maintenance_app = FastAPI(lifespan=_standing)
    bearer = f"Bearer {dex_issuer.mint('alice', connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}" if openfga_store is not None else "Bearer t"
    try:
        with TestClient(catalog_app, headers={"Authorization": bearer}) as catalog, TestClient(maintenance_app) as maintenance:
            publisher = OwedPublisher(BusDouble(), catalog_app.state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
            lineage = BusEmitter(publisher, LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog"))
            monkeypatch.setattr(catalog_app.state, "lineage_emitter", lineage, raising=False)
            if catalog_control is not None:
                monkeypatch.setattr(catalog_app.state, "control_emitter", catalog_control, raising=False)
            if openfga_store is not None:
                yield TwoServices(catalog, maintenance, StoreTuples(openfga_store), s3)
                return
            store = TupleStore()
            governed = governed_settings()
            catalog_app.dependency_overrides[catalog_settings] = lambda: governed
            monkeypatch.setattr(catalog_app.state, "oidc", MagicMock())
            act_as(catalog, "alice")
            monkeypatch.setattr(catalog_app.state, "fga", store)
            yield TwoServices(catalog, maintenance, store, s3)
    finally:
        catalog_app.dependency_overrides.clear()
        catalog_settings.cache_clear()
        maintenance_settings.cache_clear()


def audited(maintenance: TestClient, *, control: ControlEmitter | None = None) -> dict[str, Any]:
    """Run maintenance's hourly audit once, as its worker does, and return the payload it logs."""
    from maintenance.services.audit import run_audit

    portal = maintenance.portal
    assert portal is not None, "the client was never entered, so what the worker stands on was never started"
    database = app_of(maintenance).state.database
    return portal.call(partial(run_audit, maintenance_settings(), queue=None, control=control or NoopControlEmitter(), database=database))


def scanned(maintenance: TestClient) -> dict[str, Any]:
    """Run maintenance's daily scan once, as its worker does, and return the payload it logs."""
    from maintenance.services.audit import run_scan

    portal = maintenance.portal
    assert portal is not None, "the client was never entered, so what the worker stands on was never started"
    return portal.call(partial(run_scan, maintenance_settings(), control=NoopControlEmitter(), database=app_of(maintenance).state.database))
