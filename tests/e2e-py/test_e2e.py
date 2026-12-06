"""End-to-end tests against a running catalog.

Set ``LANCE_REST_E2E_URL`` (e.g. http://localhost:2333) to run; skipped otherwise.
``scripts/e2e_live.sh`` derives it — and the bearer and the warehouse below — from the deployed release.
"""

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
#: The estate is AUTHENTICATED (owner ruling 2026-08-26). Every ``/v1/*`` route sits behind the v1
#: router's ``authorize`` dependency, so an anonymous request never reaches a handler: it is 401 at the
#: door, and with a valid bearer it is 403 on any object the caller holds no rung on. Empty = an
#: auth-off bring-up, and then the header is simply omitted.
TOKEN = credential(Credential.TOKEN)
AUTH = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
ARROW = {**AUTH, "content-type": ARROW_STREAM_MEDIA_TYPE}

#: The suite's namespace in the suites' warehouse (`topology.WAREHOUSE`).
NS = "e2e-ns"

pytestmark = pytest.mark.e2e


def _fresh(namespace: str, stem: str) -> str:
    """A table id no previous run can have claimed.

    A FIXED id would collect a trash record per run on a long-lived estate. ``LANCE_TRASH_GRACE_DAYS`` is
    7 on the deployed release, so a plain drop is RECOVERABLE: its table keeps a trash record, under its
    uuid, for a week, and an undrop of a name several dropped tables held answers 409 asking which one
    (ADR 0173 §9). A fresh id names one table per run.
    """
    return f"{namespace}{CATALOG_DELIMITER}{stem}{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def base() -> str:
    if not URL:
        pytest.skip("set LANCE_REST_E2E_URL to run e2e tests")
    skip_unless_live(f"{URL}/livez", what="the catalog")
    return URL.rstrip("/")


@pytest.fixture
def namespace(base: str) -> str:
    """The suite's namespace, `<warehouse>$e2e-ns`, through the spec's create door.

    Function-scoped and idempotent (a 409 keeps the namespace): the lifecycle test drops it at the end, so each test
    re-establishes it rather than depending on the order the tests ran in.
    """
    return create_namespace(base, NS, AUTH)


def test_full_lifecycle(base: str, namespace: str) -> None:
    table = _fresh(namespace, "t")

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

    # Cleanup, and `purge=true` is what makes it cleanup: an unpurged drop leaves a live trash record
    # holding the id and its grants for the whole grace window.
    assert requests.post(f"{base}/v1/table/{table}/drop?purge=true", headers=AUTH).status_code == 200
    assert requests.post(f"{base}/v1/namespace/{namespace}/drop", headers=AUTH).status_code == 200
