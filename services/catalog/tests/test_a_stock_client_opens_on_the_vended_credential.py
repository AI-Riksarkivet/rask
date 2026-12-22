"""A stock Lance client reaches the store with the credential and the endpoint the catalog vended.

The client brings a key the store refuses, so a table it opens was opened on the vended one. It cannot come without a
key: moto lets an unsigned request through.
"""

import http.client
import json
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import boto3
import httpx
import lance
import lance_namespace
import pyarrow as pa
import pytest
from moto.sts.models import sts_backends
from vending_catalog import REGION, VendingStore, refused_key, vending_catalog_env, vending_store

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.naming import UUID_PROPERTY
from tests.iam_verdict import permits
from tests.live_server import serve


#: The account moto files every role and session under.
_ACCOUNT = "123456789012"


@pytest.fixture
def store(two_stores: Any, tmp_path: Path) -> VendingStore:  # noqa: ANN401 — conftest.TwoStores
    """The estate bucket, a role that may use it, and the token the catalog exchanges for that role."""
    return vending_store(two_stores, tmp_path)


@pytest.fixture
def catalog_url(store: VendingStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The real catalog under uvicorn, vending through moto's STS. The environment holds no key."""
    vending_catalog_env(store, monkeypatch)
    from catalog.core.config import get_settings
    from catalog.main import app

    with serve(app) as url:
        yield url
    get_settings.cache_clear()


_SIGNER = re.compile(r"Credential=([^/]+)/")


def _catalogs_own(role_arn: str) -> Callable[[str], bool]:
    """Whether an access key is a session the catalog took for its own IO under `role_arn`, by moto's record."""

    def _owned(key: str) -> bool:
        return any(
            role.access_key_id == key and role.role_arn == role_arn and role.session_name == "catalog" for role in sts_backends[_ACCOUNT]["aws"].assumed_roles
        )

    return _owned


def _catalog_only(upstream: str, admits: Callable[[str], bool]) -> ThreadingHTTPServer:
    """A forwarding proxy to `upstream` that answers 403 to any request not signed with a key `admits`.

    It stands for the catalog's in-cluster store address, which an off-cluster client cannot reach.
    """
    target = urlsplit(upstream)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _body(self) -> bytes:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                out = bytearray()
                while size := int(self.rfile.readline().split(b";")[0], 16):
                    out += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
                return out.take_bytes()
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _forward(self) -> None:
            body = self._body()
            signer = _SIGNER.search(self.headers.get("Authorization", ""))
            if signer is None or not admits(signer.group(1)):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            headers = {k: v for k, v in self.headers.items() if k.lower() not in ("transfer-encoding", "content-length", "connection")}
            conn = http.client.HTTPConnection(target.hostname or "", target.port, timeout=60)
            conn.request(self.command, self.path, body=body, headers=headers)
            answer = conn.getresponse()
            payload = answer.read()
            self.send_response(answer.status)
            for k, v in answer.getheaders():
                if k.lower() not in ("transfer-encoding", "content-length", "connection"):
                    self.send_header(k, v)
            # A HEAD answers the object's own length, which is the size Lance reads.
            self.send_header("Content-Length", answer.getheader("Content-Length", "0") if self.command == "HEAD" else str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
            conn.close()

        do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = _forward

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    return proxy


@pytest.fixture
def off_cluster_catalog_url(store: VendingStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The real catalog, reaching the store at an address only its own session passes and vending the store's real one.

    It is addressed under its public prefix, which the platform's Gateway forwards unrewritten.
    """
    proxy = _catalog_only(store.url, _catalogs_own(store.role_arn))
    internal = f"http://127.0.0.1:{proxy.server_address[1]}"
    vending_catalog_env(store, monkeypatch, LANCE_S3_ENDPOINT=internal, LANCE_S3_VENDED_ENDPOINT=store.url, LANCE_PUBLIC_PATH_PREFIX="/api/catalog")
    from catalog.core.config import get_settings
    from catalog.main import app

    with serve(app) as served:
        yield f"{served}/api/catalog"
    get_settings.cache_clear()
    proxy.shutdown()


def test_a_stock_client_opens_a_table_on_the_vended_credential_and_not_its_environment(store: VendingStore, catalog_url: str) -> None:
    namespace = f"lance_catalog$db{uuid.uuid4().hex[:8]}"
    with httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
        rows = encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())}))
        created = catalog.post(f"/v1/table/{namespace}$t/create", content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert created.status_code == 200, created.text
        location = created.json()["location"]

    # The client's own credential is one the store refuses.
    own = refused_key(store)
    with pytest.raises(ValueError, match="InvalidAccessKeyId"):
        lance.dataset(location, storage_options=own).count_rows()

    stock = lance_namespace.connect("rest", {"uri": catalog_url})
    dataset = lance.dataset(namespace_client=stock, table_id=[*namespace.split("$"), "t"], storage_options=own)

    assert dataset.count_rows() == 3


def test_a_stock_client_off_the_cluster_creates_and_appends_through_the_endpoint_vended_for_it(store: VendingStore, off_cluster_catalog_url: str) -> None:
    """The table is named `sp ace`, which pylance's Rust client sends as `sp+ace` and another client as `sp%20ace`. Both must
    reach the same table."""
    namespace = f"lance_catalog$db{uuid.uuid4().hex[:8]}"
    with httpx.Client(base_url=off_cluster_catalog_url, timeout=60) as catalog:
        assert catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200

    stock = lance_namespace.connect("rest", {"uri": off_cluster_catalog_url})
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    lance.write_dataset(
        rows, namespace_client=stock, table_id=[*namespace.split("$"), "sp ace"], mode="create", data_storage_version="2.2", enable_stable_row_ids=True
    )
    lance.write_dataset(pa.table({"id": pa.array([3], pa.int64())}), namespace_client=stock, table_id=[*namespace.split("$"), "sp ace"], mode="append")

    assert lance.dataset(namespace_client=stock, table_id=[*namespace.split("$"), "sp ace"]).to_table().column("id").to_pylist() == [1, 2, 3]
    # Its first commit landed where the declare placed it: under the uuid the catalog minted.
    with httpx.Client(base_url=off_cluster_catalog_url, timeout=60) as catalog:
        described = catalog.post(f"/v1/table/{namespace}$sp%20ace/describe", json={"vend_credentials": False}).json()
    assert described["location"] == f"s3://{store.bucket}/{described['properties'][UUID_PROPERTY]}", described


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(list(ids), pa.int64())})


def _created(catalog: httpx.Client, _two_stores: Any, namespace: str, name: str) -> None:  # noqa: ANN401 — conftest.TwoStores
    made = catalog.post(
        f"/v1/table/{quote(f'{namespace}${name}', safe='$')}/create",
        content=encode_arrow_stream(_rows(1, 2, 3)),
        headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE},
    )
    assert made.status_code == 200, made.text


def _registered(catalog: httpx.Client, two_stores: Any, namespace: str, name: str) -> None:  # noqa: ANN401 — conftest.TwoStores
    """Write a table outside the catalog, in a directory named after it, and register it under that spelling."""
    options = {"endpoint": two_stores.url, "allow_http": "true", "region": REGION, **two_stores.estate.model_dump()}
    written = f"s3://{two_stores.estate_bucket}/{namespace}-registered/{quote(name)}"
    lance.write_dataset(_rows(1, 2, 3), written, storage_options=options, data_storage_version="2.2", enable_stable_row_ids=True)
    made = catalog.post(f"/v1/table/{quote(f'{namespace}${name}', safe='$')}/register", json={"location": f"{namespace}-registered/{name}"})
    assert made.status_code == 200, made.text


def _keys_held(two_stores: Any, location: str) -> list[str]:  # noqa: ANN401 — conftest.TwoStores
    """Every key the store holds under the table at `location`, decoded once as pylance decodes it."""
    bucket, _, prefix = decoded_path(location).partition("/")
    s3 = boto3.client("s3", endpoint_url=two_stores.url, region_name=REGION, **two_stores.estate.model_dump())  # noqa: TID251 — a test reading moto
    return [str(item["Key"]) for item in s3.list_objects_v2(Bucket=bucket, Prefix=f"{prefix}/").get("Contents", [])]


@pytest.mark.parametrize(
    ("make", "name"),
    [
        pytest.param(_created, "räksmörgås", id="created-with-a-non-ascii-name"),
        pytest.param(_created, "growth%", id="created-with-a-percent-name"),
        pytest.param(_registered, "räksmörgås", id="registered-at-a-non-ascii-location"),
    ],
)
def test_every_vend_reaches_the_keys_the_store_keeps_for_the_table(
    two_stores: Any,  # noqa: ANN401 — conftest.TwoStores
    store: VendingStore,
    catalog_url: str,
    make: Callable[[httpx.Client, Any, str, str], None],
    name: str,
) -> None:
    """A location holding `%` or a non-ASCII character is answered percent-encoded, and pylance opens the key it decodes to. A
    session policy written for the encoded spelling would reach none of the table's bytes.

    moto does not enforce a session policy, so the read and write go through either way. The policy each vend sent is judged
    by moto's IAM evaluator against the keys the store holds.
    """
    namespace = f"lance_catalog$db{uuid.uuid4().hex[:8]}"
    path = quote(f"{namespace}${name}", safe="$")
    with httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
        make(catalog, two_stores, namespace, name)
        location = str(catalog.post(f"/v1/table/{path}/describe", json={"vend_credentials": False}).json()["location"])
    issued = len(sts_backends[_ACCOUNT]["aws"].assumed_roles)

    stock = lance_namespace.connect("rest", {"uri": catalog_url})
    lance.write_dataset(_rows(4), namespace_client=stock, table_id=[*namespace.split("$"), name], mode="append", storage_options=refused_key(store))
    read = lance.dataset(namespace_client=stock, table_id=[*namespace.split("$"), name], storage_options=refused_key(store)).to_table().column("id").to_pylist()

    assert sorted(read) == [1, 2, 3, 4]
    vended = [json.loads(role.policy) for role in sts_backends[_ACCOUNT]["aws"].assumed_roles[issued:] if role.policy and role.session_name != "catalog"]
    assert vended, "the stock client was vended no credential"
    keys = _keys_held(two_stores, location)
    assert keys, f"precondition: the store holds the table's bytes under {decoded_path(location)}"
    unreadable = sorted({key for key in keys for policy in vended if not permits(policy, "s3:GetObject", store.bucket, key)})
    unwritable = [key for key in keys if "/data/" in key and not any(permits(policy, "s3:PutObject", store.bucket, key) for policy in vended)]
    assert (unreadable, unwritable) == ([], []), f"a vend for {location} is scoped to another prefix: {vended}"
