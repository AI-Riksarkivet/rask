"""An update whose predicate matches no row commits no version, and the door answers it as such ([[LH-631]]).

Measured on pylance 15.0.0 (2026-12-03): ``LanceDataset.update`` with a predicate no row meets returns
``{"num_rows_updated": 0}`` and commits nothing, so the door's capture finds no staged version. The door answers
``updated_rows=0`` at the version it planned on, and tells no one of a write it did not make: a lineage event pinned to
that version would credit this request with another's version.
"""

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.app_state import app_of
from tests.lineage_emitter_double import LineageEmitterDouble


TABLE = "lance_catalog$db$t"


def test_an_update_matching_no_row_answers_zero_at_the_planned_version_and_tells_no_one(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client = real_ns_client
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())}))
    assert client.post(f"/v1/table/{TABLE}/create", content=rows, headers={"content-type": ARROW_STREAM_MEDIA_TYPE}).status_code == 200
    location = client.post(f"/v1/table/{TABLE}/describe", json={}).json()["location"]
    recorder = LineageEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "lineage_emitter", recorder, raising=False)

    unmatched = client.post(f"/v1/table/{TABLE}/update", json={"updates": [["id", "id + 10"]], "predicate": "id > 100"})
    matched = client.post(f"/v1/table/{TABLE}/update", json={"updates": [["id", "id + 10"]], "predicate": "id = 1"})

    assert (unmatched.status_code, unmatched.json()) == (200, {"updated_rows": 0, "version": 1}), unmatched.text
    assert (matched.status_code, matched.json()) == (200, {"updated_rows": 1, "version": 2}), matched.text
    assert [write["version"] for write in recorder.writes] == [2], recorder.writes
    assert sorted(lance.dataset(location).to_table().column("id").to_pylist()) == [2, 11]
