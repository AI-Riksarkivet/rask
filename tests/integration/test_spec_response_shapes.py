"""A row count and an analyzed plan are answered as JSON, as the spec says.

Lance's Rust client refuses a plan sent as `text/plain`. The Python client accepts it, so the tests check the media type.
"""

from unittest.mock import MagicMock

import pyarrow as pa
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


def _json_media(resp: object) -> str:
    return (getattr(resp, "headers", {}) or {}).get("content-type", "")


def test_count_rows_answers_a_json_integer(real_ns_client: TestClient) -> None:
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array(range(7), pa.int64())}))
    assert real_ns_client.post("/v1/table/lance_catalog$db$t/create", content=rows, headers={"content-type": ARROW_STREAM_MEDIA_TYPE}).status_code == 200
    resp = real_ns_client.post("/v1/table/lance_catalog$db$t/count_rows", json={})
    assert resp.status_code == 200, resp.text
    assert "application/json" in _json_media(resp), f"spec declares application/json; got {_json_media(resp)!r}"
    assert resp.json() == 7, "the spec's bare integer, not a string"


def test_analyze_plan_answers_a_json_string(client: TestClient, fake_ns: MagicMock) -> None:
    fake_ns.analyze_table_query_plan.return_value = "AnalyzeExec: metrics=[]"
    resp = client.post("/v1/table/lance_catalog$db$t/analyze_plan", json={"vector": {"single_vector": [1.0]}, "k": 1})
    assert resp.status_code == 200, resp.text
    assert "application/json" in _json_media(resp)
    assert resp.json() == "AnalyzeExec: metrics=[]"
