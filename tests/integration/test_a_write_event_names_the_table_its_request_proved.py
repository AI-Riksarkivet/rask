"""A table is deregistered just after a write to it commits, and the event still names the table the rows landed in.

The door knows the table from right before the commit. Asked again afterwards, the catalog has no table there, and the
commit's provenance would be filed under none.
"""

from typing import Any

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from catalog.services.tables import writes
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
    insert = writes.insert_into_table

    def deregistered_once_landed(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the insert's own answer, passed through
        landed = insert(*args, **kwargs)
        deregistered = client.post(f"/v1/table/{TABLE}/deregister", json={})
        assert deregistered.status_code == 200, deregistered.text
        return landed

    monkeypatch.setattr(writes, "insert_into_table", deregistered_once_landed)

    inserted = client.post(f"/v1/table/{TABLE}/insert", content=_rows(2), headers={"content-type": ARROW_STREAM_MEDIA_TYPE})

    assert inserted.status_code == 200, inserted.text
    announced = [(write["uuids"].table_uuid, write["source_uri"]) for write in recorder.writes if write["version"] == 2]
    assert announced == [(described["properties"][UUID_PROPERTY], described["location"])], recorder.writes
