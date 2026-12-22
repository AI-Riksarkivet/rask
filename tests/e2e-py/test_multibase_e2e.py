"""A table created on approved data bases keeps its data files there, and the credential the catalog vends reads them.

An estate allows such tables by naming the buckets in the chart's `catalog.multibase.dataBases`, and most name none.
"""

import os
import uuid

import lance
import pyarrow as pa
import pytest
import requests
from credentials import Credential, credential
from liveness import skip_unless_live
from topology import create_namespace

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import CATALOG_DELIMITER


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
TOKEN = credential(Credential.TOKEN)
#: Two buckets that exist and that the catalog's allowlist names. There is no default, since most estates have none.
BASE_A = os.environ.get("LANCE_E2E_BASE_A", "")
BASE_B = os.environ.get("LANCE_E2E_BASE_B", "")

pytestmark = pytest.mark.e2e


def _auth() -> dict[str, str]:
    return {"authorization": f"Bearer {TOKEN}"}


def _arrow_many_rows(n: int = 4000) -> bytes:
    table = pa.table({"id": pa.array(range(n), pa.int64()), "v": pa.array([str(i) for i in range(n)])})
    return encode_arrow_stream(table)


@pytest.fixture(scope="module")
def catalog() -> str:
    if not CATALOG or not TOKEN:
        pytest.skip("set LANCE_E2E_CATALOG_URL and the run's token credential (deployed stack with multibase allowlist)")
    skip_unless_live(f"{CATALOG}/livez", what="the catalog")
    return CATALOG


@pytest.fixture(scope="module")
def catalog_ns(catalog: str) -> str:
    """The table's namespace, `<warehouse>$mbns`. The run's token must own it, or the create is refused with a 403."""
    return create_namespace(catalog, "mbns", _auth())


def test_multibase_redirects_data_and_reads_fan_out(catalog: str, catalog_ns: str) -> None:
    if not (BASE_A and BASE_B):
        pytest.skip(
            "set LANCE_E2E_BASE_A + LANCE_E2E_BASE_B to two buckets that are BOTH on the deployed "
            "catalog's LANCE_MULTIBASE_DATA_BASES allowlist and physically provisioned "
            "(multi-base is an operator opt-in and is off on this estate)"
        )
    tbl = f"{catalog_ns}{CATALOG_DELIMITER}mb{uuid.uuid4().hex[:8]}"
    try:
        r = requests.post(
            f"{catalog}/v1/table/{tbl}/create",
            params=[("data_base", BASE_A), ("data_base", BASE_B)],
            data=_arrow_many_rows(),
            headers={**_auth(), "content-type": ARROW_STREAM_MEDIA_TYPE},
            timeout=60,
        )
        assert r.status_code == 200, r.text
        # The credential this describe vends covers the bases the table was created on.
        described = requests.post(f"{catalog}/v1/table/{tbl}/describe", json={"vend_credentials": True}, headers=_auth(), timeout=60)
        assert described.status_code == 200, described.text
        opened = lance.dataset(r.json()["location"], storage_options=dict(described.json()["storage_options"]))

        paths = {base_id: base.path for base_id, base in opened.base_paths().items()}
        held = [paths.get(data_file.base_id) for fragment in opened.get_fragments() for data_file in fragment.data_files()]
        approved = tuple(f"{base.rstrip('/')}/" for base in (BASE_A, BASE_B))
        assert held and all(path is not None and path.startswith(approved) for path in held), f"data files outside the approved bases: {held}"

        read = opened.to_table(columns=["id", "v"]).sort_by("id")
        assert read.to_pydict() == {"id": list(range(4000)), "v": [str(i) for i in range(4000)]}
    finally:
        requests.post(f"{catalog}/v1/table/{tbl}/drop", params={"purge": "true"}, json={}, headers=_auth(), timeout=60)
