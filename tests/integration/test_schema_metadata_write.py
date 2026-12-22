"""Updating a table's properties sets the keys it names, deletes the ones it sets to null and keeps the rest.

The spec's text says "Replace", and Lance merges. A replace would also drop the `lineage.*` keys, which no caller sees.
"""

import lance
import pyarrow as pa
from fastapi.testclient import TestClient

from catalog.core.lineage_metadata import build_lineage_metadata
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.lancekit.features import DATA_STORAGE_VERSION_KEY, STABLE_ROW_IDS_KEY
from lakehouse.naming import UUID_PROPERTY


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}


def _create(client: TestClient, table: str, *, stamp_lineage: bool = False) -> None:
    """Create `m1$<table>`, with the `lineage.*` keys on it when `stamp_lineage` is set."""
    client.post("/v1/namespace/lance_catalog$m1/create", json={})
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    created = client.post(f"/v1/table/lance_catalog$m1${table}/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    if stamp_lineage:
        # The catalog writes these keys only when it announces lineage, which needs a bus, and refuses a create that
        # carries them. The test therefore writes them with pylance.
        stamp = build_lineage_metadata(namespace="m1")
        lance.dataset(str(created.json()["location"])).update_schema_metadata(dict(stamp))


def _properties(client: TestClient, table: str) -> dict[str, str]:
    """The table's own properties, without the two about its file format that describe adds."""
    resp = client.post(f"/v1/table/lance_catalog$m1${table}/describe?load_detailed_metadata=true", json={})
    assert resp.status_code == 200, resp.text
    return {key: value for key, value in (resp.json().get("metadata") or {}).items() if key not in (DATA_STORAGE_VERSION_KEY, STABLE_ROW_IDS_KEY)}


def _location(client: TestClient, table: str) -> str:
    resp = client.post(f"/v1/table/lance_catalog$m1${table}/describe", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return str(body.get("table_uri") or body["location"])


def test_null_value_deletes_the_key(real_ns_client: TestClient) -> None:
    _create(real_ns_client, "t1")
    seeded = real_ns_client.post("/v1/table/lance_catalog$m1$t1/schema_metadata/update", json={"owner": "alice", "tier": "served"})
    assert seeded.status_code == 200, seeded.text
    assert _properties(real_ns_client, "t1") == {"owner": "alice", "tier": "served"}

    resp = real_ns_client.post("/v1/table/lance_catalog$m1$t1/schema_metadata/update", json={"tier": None})
    assert resp.status_code == 200, resp.text
    assert _properties(real_ns_client, "t1") == {"owner": "alice"}
    assert resp.json() == {"owner": "alice"}


def test_omitting_a_key_is_a_merge_not_a_replace(real_ns_client: TestClient) -> None:
    _create(real_ns_client, "t2")
    real_ns_client.post("/v1/table/lance_catalog$m1$t2/schema_metadata/update", json={"owner": "alice", "tier": "served"})

    resp = real_ns_client.post("/v1/table/lance_catalog$m1$t2/schema_metadata/update", json={"owner": "bob"})
    assert resp.status_code == 200, resp.text
    assert _properties(real_ns_client, "t2") == {"owner": "bob", "tier": "served"}


def test_delete_does_not_drop_lineage_coordinates(real_ns_client: TestClient) -> None:
    # The catalog hides the `lineage.*` keys from its answers, so the test looks for them in the file.
    _create(real_ns_client, "t3", stamp_lineage=True)
    real_ns_client.post("/v1/table/lance_catalog$m1$t3/schema_metadata/update", json={"owner": "alice"})

    resp = real_ns_client.post("/v1/table/lance_catalog$m1$t3/schema_metadata/update", json={"owner": None})
    assert resp.status_code == 200, resp.text
    assert _properties(real_ns_client, "t3") == {}
    assert resp.json() == {}

    on_disk = lance.dataset(_location(real_ns_client, "t3")).schema.metadata or {}
    table_uuid = real_ns_client.post("/v1/table/lance_catalog$m1$t3/describe", json={}).json()["properties"][UUID_PROPERTY]
    assert on_disk.get(b"lineage.dataset_id") == table_uuid.encode(), on_disk
    assert on_disk.get(b"lineage.namespace") == b"m1", on_disk


def test_a_field_metadata_update_replaces_only_the_entries_that_ask(real_ns_client: TestClient) -> None:
    """One request may replace the metadata of one field and merge into that of another."""
    real_ns_client.post("/v1/namespace/lance_catalog$m1/create", json={})
    rows = pa.table({"id": pa.array([1], pa.int64()), "v": ["a"]})
    assert real_ns_client.post("/v1/table/lance_catalog$m1$t4/create", content=encode_arrow_stream(rows), headers=ARROW).status_code == 200
    seeded = real_ns_client.post(
        "/v1/table/lance_catalog$m1$t4/update_field_metadata",
        json={"updates": [{"path": "id", "metadata": {"unit": "n", "note": "x"}}, {"path": "v", "metadata": {"desc": "text", "note": "x"}}]},
    )
    assert seeded.status_code == 200, seeded.text

    resp = real_ns_client.post(
        "/v1/table/lance_catalog$m1$t4/update_field_metadata",
        json={"updates": [{"path": "id", "metadata": {"unit": "count"}, "replace": True}, {"path": "v", "metadata": {"lang": "sv", "note": None}}]},
    )

    assert resp.status_code == 200, resp.text
    schema = lance.dataset(_location(real_ns_client, "t4")).schema
    assert (schema.field("id").metadata, schema.field("v").metadata) == ({b"unit": b"count"}, {b"desc": b"text", b"lang": b"sv"})
