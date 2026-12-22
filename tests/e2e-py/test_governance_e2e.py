"""One flow through a catalog with sign-in and authorization on: creating, writing, being refused, and lineage.

`make governance-chain` brings up the stack it needs. Skipped unless `LANCE_E2E_AUTH_SERVER` is set.
"""

import json
import os
import time
from collections.abc import Callable
from typing import Final

import pyarrow as pa
import pytest
import requests
from commit_feed import author_sub
from credentials import Credential, credential
from fga_store import read, tuples_on
from lance_namespace import ErrorCode
from liveness import skip_unless_live
from principals import DEX_CLIENT, DEX_SCOPE, principal_of
from refusals import assert_refused, described, namespace_uuid
from topology import OUTSIDER, create_namespace, namespace_id

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.openlineage import run_id_for
from lakehouse.governed import fga_ids
from lakehouse.governed.principal import is_principal
from lakehouse.naming import UUID_PROPERTY


SERVER = os.environ.get("LANCE_E2E_AUTH_SERVER", "")
DEX = os.environ.get("LANCE_E2E_DEX", "http://localhost:5556/dex")
#: The sign-in client's secret, which its password grant must carry. The default is the development Dex's.
DEX_SECRET = credential(Credential.DEX_SECRET, "lance-catalog-secret")
ARROW: Final = frozendict({"content-type": ARROW_STREAM_MEDIA_TYPE})

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def stack() -> str:
    if not SERVER:
        pytest.skip("set LANCE_E2E_AUTH_SERVER to run the governance e2e")
    skip_unless_live(f"{SERVER}/livez", what="the catalog")
    skip_unless_live(f"{DEX}/.well-known/openid-configuration", what="Dex")
    return SERVER.rstrip("/")


def _token(username: str) -> str:
    data = {
        "grant_type": "password",
        "client_id": DEX_CLIENT,
        "username": username,
        "password": "password",
        "scope": DEX_SCOPE,
        "client_secret": DEX_SECRET,
    }
    resp = requests.post(f"{DEX}/token", data=data, timeout=10)
    body = resp.json()
    assert "id_token" in body, f"Dex token grant failed ({resp.status_code}): {body}"
    return body["id_token"]


def _sub(token: str) -> str:
    """The principal the catalog keys this bearer on."""
    return principal_of(SERVER, token)


def _get_json(url: str, headers: dict | None = None) -> dict:
    """The JSON at `url`, or `{}` when the request or the decoding fails, so that a poll goes on to its limit.

    The catalog answers these reads per table, so a read without a bearer is refused on every poll.
    """
    try:
        return requests.get(url, headers=headers, timeout=10).json()
    except Exception:
        return {}


def _poll(fn: Callable[[], object], want: object, *, tries: int = 60, delay: float = 1.0) -> object:
    """Ask `fn` until it answers `want` or the tries run out; its last answer."""
    last: object = None
    for _ in range(tries):
        last = fn()
        if last == want:
            return last
        time.sleep(delay)
    return last


def test_governance_flow(stack: str) -> None:
    """Alice makes a namespace and two tables, writes them and derives one from the other.

    She owns what she made, the commit feed names her as the author, and the derived table is listed downstream. A person
    with no grant is refused and changes nothing.
    """
    server = stack
    alice = _token("alice@example.com")
    alice_sub = _sub(alice)
    outsider = _token(OUTSIDER)
    ah = {"Authorization": f"Bearer {alice}"}
    bh = {"Authorization": f"Bearer {outsider}"}
    ns = namespace_id(f"gov{os.getpid()}")
    raw, cleaned = f"{ns}$raw", f"{ns}$cleaned"

    assert requests.post(f"{server}/v1/namespace/{ns}/create", json={}, timeout=10).status_code == 401

    create_namespace(server, f"gov{os.getpid()}", ah)
    try:
        rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
        create = requests.post(f"{server}/v1/table/{raw}/create", headers={**ah, **ARROW}, data=encode_arrow_stream(rows), timeout=30)
        assert create.status_code == 200, create.text
        sc = requests.post(f"{server}/v1/table/{cleaned}/create", headers={**ah, **ARROW}, data=encode_arrow_stream(rows), timeout=30)
        assert sc.status_code == 200, sc.text
        # The creates wrote these tuples; the test writes none.
        ns_uuid = namespace_uuid(server, ns, ah)
        namespace_object = fga_ids.namespace_object(ns_uuid)
        standing = described(server, raw, ah)
        table_object = fga_ids.table_object(standing["properties"][UUID_PROPERTY])
        alice_user = fga_ids.user_object(alice_sub)
        assert (alice_user, "owner") in _held(namespace_object)
        assert {(alice_user, "owner"), (namespace_object, "parent")} <= _held(table_object)

        # An owner may write.
        appended = requests.post(f"{server}/v1/table/{raw}/insert", headers={**ah, **ARROW}, data=encode_arrow_stream(rows), timeout=30)
        assert appended.status_code == 200, appended.text

        for door in ("describe", "drop"):
            assert_refused(
                lambda door=door: requests.post(f"{server}/v1/table/{raw}/{door}", headers=bh, json={}, timeout=10),
                status=403,
                code=ErrorCode.PERMISSION_DENIED,
                unchanged=lambda: (described(server, raw, ah), tuples_on(table_object)),
                foreign={alice_sub, standing["location"], standing["properties"][UUID_PROPERTY], ns_uuid},
            )

        # The feed reads the bus, which an announcement reaches after its commit has answered, so it is polled.
        def _raw_authors() -> set[str | None]:
            rows = _get_json(f"{server}/management/v1/commit-events?table={raw}&limit=500", ah).get("events", [])
            return {author_sub(row["event"].get("data")) for row in rows}

        authors = _poll(lambda: alice_sub in _raw_authors(), True)
        assert authors is True, f"expected a feed row for {raw} authored by {alice_sub}, got authors {_raw_authors()}"

        # A pipeline's write names its run and the input it read, and the catalog keeps both with the commit.
        run = {
            "x-rask-run-id": run_id_for(f"promote-{ns}-{os.getpid()}"),
            "x-rask-job-namespace": "e2e-pipeline",
            "x-rask-job": "promote_raw_to_cleaned",
            "x-rask-inputs": json.dumps([{"table": raw.split("$"), "version": 1}]),
        }
        promoted = requests.post(f"{server}/v1/table/{cleaned}/insert", headers={**ah, **ARROW, **run}, data=encode_arrow_stream(rows), timeout=30)
        assert promoted.status_code == 200, promoted.text

        downstream = _get_json(f"{server}/management/v1/table/{raw}/downstream", ah)
        down = [table["name"] for table in downstream.get("tables", [])]
        assert down == [cleaned], f"expected {cleaned} derived from {raw}, got {downstream}"

        # Every user in the store is a principal, `<idp-id>~<subject>`, which names its identity provider.
        users = _store_users()
        assert fga_ids.user_object(alice_sub) in users, f"the store holds no tuple naming alice's principal {alice_sub}, so the claim would pass vacuously"
        bare = sorted(user for user in users if user != fga_ids.USER_WILDCARD and not is_principal(fga_ids.subject_of(user.removeprefix("user:"))))
        assert not bare, f"the store holds subjects that name no identity provider: {bare}"
    finally:
        # Purged, so that the session's teardown can drop their namespace (`topology.drop_created`).
        for table in (raw, cleaned):
            requests.post(f"{server}/v1/table/{table}/drop", headers=ah, params={"purge": "true"}, json={}, timeout=30)


def _held(obj: str) -> set[tuple[str, str]]:
    """The `(user, relation)` pairs the store holds on `obj`."""
    return {(user, relation) for user, relation, _ in tuples_on(obj)}


def _store_users() -> set[str]:
    """Every `user:` subject a tuple in the store names."""
    return {held["key"]["user"] for held in read() if held["key"]["user"].startswith("user:")}
