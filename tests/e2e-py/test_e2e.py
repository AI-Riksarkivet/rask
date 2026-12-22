"""A table's life at a running catalog over plain HTTP. Set `LANCE_REST_E2E_URL` (e.g. http://localhost:2333) to run it."""

import os
import uuid

import pyarrow as pa
import pytest
import requests
from credentials import Credential, credential
from liveness import skip_unless_live
from topology import create_namespace

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import CATALOG_DELIMITER


URL = os.environ.get("LANCE_REST_E2E_URL", "")
#: Empty on a catalog run without authentication, and then no header is sent.
TOKEN = credential(Credential.TOKEN)
AUTH = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
ARROW = {**AUTH, "content-type": ARROW_STREAM_MEDIA_TYPE}

#: The suite's namespace in the suites' warehouse (`topology.WAREHOUSE`).
NS = "e2e-ns"

pytestmark = pytest.mark.e2e


def _fresh(namespace: str, stem: str) -> str:
    """A table id no earlier run has used, since a dropped table can keep a trash record under its name for days."""
    return f"{namespace}{CATALOG_DELIMITER}{stem}{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def base() -> str:
    if not URL:
        pytest.skip("set LANCE_REST_E2E_URL to run e2e tests")
    skip_unless_live(f"{URL}/livez", what="the catalog")
    return URL.rstrip("/")


@pytest.fixture
def namespace(base: str) -> str:
    """The suite's namespace, `<warehouse>$e2e-ns`, created unless it exists."""
    return create_namespace(base, NS, AUTH)


def test_full_lifecycle(base: str, namespace: str) -> None:
    table = _fresh(namespace, "t")

    try:
        rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "name": ["a", "b", "c"]})
        assert requests.post(f"{base}/v1/table/{table}/create?mode=overwrite", data=encode_arrow_stream(rows), headers=ARROW).status_code == 200

        assert (
            requests.post(
                f"{base}/v1/table/{table}/insert?mode=append",
                data=encode_arrow_stream(pa.table({"id": pa.array([4], pa.int64()), "name": ["d"]})),
                headers=ARROW,
            ).status_code
            == 200
        )
        assert int(requests.post(f"{base}/v1/table/{table}/count_rows", json={}, headers=AUTH).text) == 4

        query = requests.post(f"{base}/v1/table/{table}/query", json={"k": 10, "filter": "id >= 2", "vector": {}}, headers=AUTH)
        assert query.headers["content-type"].startswith("application/vnd.apache.arrow.file")
        assert pa.ipc.open_file(pa.BufferReader(query.content)).read_all().num_rows == 3

        updated = requests.post(f"{base}/v1/table/{table}/update", json={"predicate": "id = 1", "updates": [["name", "'X'"]]}, headers=AUTH)
        assert (updated.status_code, updated.json()["updated_rows"]) == (200, 1), updated.text
        row = requests.post(f"{base}/v1/table/{table}/query", json={"k": 10, "filter": "id = 1", "vector": {}}, headers=AUTH)
        assert pa.ipc.open_file(pa.BufferReader(row.content)).read_all().column("name").to_pylist() == ["X"]

        assert requests.post(f"{base}/v1/table/{table}/tags/create", json={"tag": "v1", "version": 1}, headers=AUTH).status_code == 200
        tagged = requests.post(f"{base}/v1/table/{table}/tags/version", json={"tag": "v1"}, headers=AUTH)
        assert (tagged.status_code, tagged.json()["version"]) == (200, 1), tagged.text
    finally:
        # Without `purge=true` the dropped table and its grants stay until the trash's grace period ends.
        dropped = requests.post(f"{base}/v1/table/{table}/drop?purge=true", headers=AUTH)
    assert dropped.status_code == 200, dropped.text
