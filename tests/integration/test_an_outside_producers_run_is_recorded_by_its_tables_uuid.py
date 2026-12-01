"""Lineage records an outside producer's run under the uuid lineage resolved when it took the event in, never one its
body claims ([[LH-522]]).

Driven through a live catalog and a live lineage, with authentication off. What lineage recorded is read from its
record, `lance_catalog$provenance$events`, through the catalog's query door, as any reader of a Lance table reads it.
"""

from pathlib import Path

import httpx
import pytest

from lakehouse.naming import UUID_PROPERTY
from tests.integration.lineage_app import live_catalog, live_lineage, recorded_by_lineage


def test_an_outside_producers_run_is_recorded_by_its_tables_uuid_not_the_one_it_claims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    forged = "00000000-0000-4000-8000-000000000000"
    event = {
        "eventType": "COMPLETE",
        "eventTime": "2026-10-05T07:00:00+00:00",
        "producer": "https://rask.invalid/pipeline",
        "run": {"runId": "run-default", "facets": {"rask_author": {"name": "dex~bob", "sub": "dex~bob"}}},
        "job": {"namespace": "pipeline", "name": "nightly"},
        "outputs": [
            {"namespace": "lance_catalog", "name": "lance_catalog$served$catalog", "facets": {"rask_lance": {"tableUuid": forged, "namespaceUuid": forged}}}
        ],
    }
    with live_catalog(tmp_path / "catalog", monkeypatch) as catalog_url, live_lineage(catalog_url, monkeypatch) as lineage_url:
        with httpx.Client(base_url=catalog_url, timeout=60) as catalog:
            assert catalog.post("/v1/namespace/lance_catalog$served/create", json={}).status_code == 200
            assert catalog.post("/v1/table/lance_catalog$served$catalog/declare", json={}).status_code == 200
            table_uuid = catalog.post("/v1/table/lance_catalog$served$catalog/describe", json={}).json()["properties"][UUID_PROPERTY]
            namespace_uuid = catalog.post("/v1/namespace/lance_catalog$served/describe", json={}).json()["properties"][UUID_PROPERTY]
        with httpx.Client(base_url=lineage_url, timeout=60) as lineage:
            assert lineage.post("/api/v1/lineage", json=event).status_code == 201
        recorded = recorded_by_lineage(catalog_url, where="job = 'pipeline/nightly'", columns=["table_uuids", "namespace_uuids"])

    assert [(row["table_uuids"], row["namespace_uuids"]) for row in recorded] == [([table_uuid], [namespace_uuid])], recorded
