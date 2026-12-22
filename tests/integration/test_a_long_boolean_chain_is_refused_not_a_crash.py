"""A SQL expression with a long chain of operators is refused 400 at every door that hands one to Lance.

Lance recurses once per operator with no limit (pylance 15), so 3,000 of them end the whole catalog process with a
segmentation fault. Each case runs in its own process, or a failing door would take pytest down.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


_CRASH_SIZED_OPERATORS = 3_000

_DRIVER = r"""
import json, os, sys
import pyarrow as pa

root, door, operators = sys.argv[1], sys.argv[2], int(sys.argv[3])
os.environ.update({"LANCE_REST_IMPL": "dir", "LANCE_REST_ROOT": root, "LANCE_S3_ACCESS_KEY_ID": "test", "LANCE_S3_SECRET_ACCESS_KEY": "test"})
from fastapi.testclient import TestClient
from lance_namespace import connect
from catalog.api.dependencies import get_namespace, get_storage_options
from catalog.core.config import get_settings
from catalog.main import app
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.options import StorageOptions

get_settings.cache_clear()
ns = connect("dir", {"root": root})
app.dependency_overrides[get_namespace] = lambda: ns
app.dependency_overrides[get_storage_options] = lambda: StorageOptions()

rows = pa.table({"id": pa.array(range(10), pa.int64()), "v": pa.array([str(i) for i in range(10)])})
value = "id" + " + 1" * operators
condition = value + " > 0"
filtered = {"k": 10, "filter": condition, "vector": {}}
aliased = {"k": 10, "columns": {"column_aliases": {"x": value}}, "vector": {}}
bodies = {
    "query": ("query", filtered),
    "query-alias": ("query", aliased),
    "explain_plan": ("explain_plan", {"query": filtered}),
    "explain_plan-alias": ("explain_plan", {"query": aliased}),
    "analyze_plan": ("analyze_plan", filtered),
    "analyze_plan-alias": ("analyze_plan", aliased),
    "count_rows": ("count_rows", {"predicate": condition}),
    "delete": ("delete", {"predicate": condition}),
    "update": ("update", {"updates": [["v", "'x'"]], "predicate": condition}),
    "update-expression": ("update", {"updates": [["id", value]]}),
    "add_columns": ("add_columns", {"new_columns": [{"name": "x", "expression": value}]}),
}
filters = {
    "merge_insert-matched": {"when_matched_update_all": "true", "when_matched_update_all_filt": condition},
    "merge_insert-by-source": {"when_not_matched_by_source_delete": "true", "when_not_matched_by_source_delete_filt": condition},
}
arrow = {"content": encode_arrow_stream(rows), "headers": {"content-type": ARROW_STREAM_MEDIA_TYPE}}
table = "/v1/table/lance_catalog$db$t"
with TestClient(app) as client:
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = client.post(f"{table}/create?mode=create", **arrow)
    assert created.status_code == 200, created.text
    if door in filters:
        resp = client.post(f"{table}/merge_insert", params={"on": "id", **filters[door]}, **arrow)
    else:
        action, body = bodies[door]
        resp = client.post(f"{table}/{action}", json=body)
    answer = resp.json() if resp.headers.get("content-type", "").endswith("json") else {}
    print(json.dumps({"status": resp.status_code, "code": answer.get("code") if isinstance(answer, dict) else None, "detail": str(answer)[:300]}))
"""


def _drive(tmp_path: Path, door: str) -> tuple[int, dict[str, object]]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("LANCE_")}
    done = subprocess.run(
        [sys.executable, "-c", _DRIVER, str(tmp_path), door, str(_CRASH_SIZED_OPERATORS)], capture_output=True, text=True, env=env, timeout=600
    )
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {"stderr": done.stderr[-600:]})


@pytest.mark.parametrize(
    ("door", "field"),
    [
        ("query", "filter"),
        ("query-alias", "columns.column_aliases"),
        ("explain_plan", "query.filter"),
        ("explain_plan-alias", "query.columns.column_aliases"),
        ("analyze_plan", "filter"),
        ("analyze_plan-alias", "columns.column_aliases"),
        ("count_rows", "predicate"),
        ("delete", "predicate"),
        ("update", "predicate"),
        ("update-expression", "updates"),
        ("add_columns", "new_columns"),
        ("merge_insert-matched", "when_matched_update_all_filt"),
        ("merge_insert-by-source", "when_not_matched_by_source_delete_filt"),
    ],
)
def test_a_crash_sized_operator_chain_is_refused_and_the_process_survives(tmp_path: Path, door: str, field: str) -> None:
    returncode, answer = _drive(tmp_path, door)

    assert returncode == 0, f"{door}: the catalog process died on a chain of {_CRASH_SIZED_OPERATORS} operators (exit {returncode}): {answer}"
    assert (answer["status"], answer["code"]) == (400, 13), f"{door} must refuse the chain as the caller's input: {answer}"
    assert f"{field} holds" in str(answer["detail"]), f"{door} refused it for another reason: {answer}"
