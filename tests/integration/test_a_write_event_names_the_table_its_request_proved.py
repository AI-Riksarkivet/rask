"""A write's event names the table its request proved before committing, whatever the location holds after.

The door re-reads its table's row right before Lance commits (ADR 0173 §7), so the uuid it holds then is the table the
rows landed in. A deregister landing between the commit and the event leaves no row at the location: a fresh read there
names no table, and the commit's provenance, filed under the event's table uuid, goes with it. The event's `dataSource`
facet is the location the read-back opened, which a reader of the event resolves the table by.
"""

from typing import Any

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from catalog.api import lineage_deps
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests.app_state import app_of
from tests.lineage_emitter_double import LineageEmitterDouble


TABLE = "lance_catalog$db$t"


def _rows(*ids: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(list(ids), pa.int64())}))


def test_an_insert_deregistered_before_its_event_is_announced_under_the_table_it_landed_in(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client = real_ns_client
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = client.post(f"/v1/table/{TABLE}/create", content=_rows(1), headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    described = client.post(f"/v1/table/{TABLE}/describe", json={}).json()
    recorder = LineageEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "lineage_emitter", recorder, raising=False)
    read_back = lineage_deps.versions.read_version_and_schema

    def deregistered_first(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the read-back's own answer, passed through
        deregistered = client.post(f"/v1/table/{TABLE}/deregister", json={})
        assert deregistered.status_code == 200, deregistered.text
        return read_back(*args, **kwargs)

    monkeypatch.setattr(lineage_deps.versions, "read_version_and_schema", deregistered_first)

    inserted = client.post(f"/v1/table/{TABLE}/insert", content=_rows(2), headers={"content-type": ARROW_STREAM_MEDIA_TYPE})

    assert inserted.status_code == 200, inserted.text
    announced = [(write["uuids"].table_uuid, write["source_uri"]) for write in recorder.writes if write["version"] == 2]
    assert announced == [(described["properties"][UUID_PROPERTY], described["location"])], recorder.writes
