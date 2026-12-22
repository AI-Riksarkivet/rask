"""A recoverable cascade and its undrop on the deployed catalog, in a warehouse and bucket of the test's own."""

import os
import uuid
from collections.abc import Iterator
from urllib.parse import quote

import pyarrow as pa
import pytest
import requests
import tenants
from credentials import Credential, credential
from liveness import skip_unless_live

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
TOKEN = credential(Credential.TOKEN)
PROJECT = os.environ.get("LANCE_E2E_PROJECT", "acme")

pytestmark = pytest.mark.e2e


def _auth(token: str = "") -> dict[str, str]:
    return {"authorization": f"Bearer {token or TOKEN}"}


@pytest.fixture(scope="module")
def catalog() -> str:
    if not CATALOG or not TOKEN:
        pytest.skip("set LANCE_E2E_CATALOG_URL and the run's token credential (a deployed stack with warehouses enabled)")
    skip_unless_live(f"{CATALOG}/livez", what="the catalog")
    return CATALOG


@pytest.fixture
def warehouse(catalog: str) -> Iterator[str]:
    """A warehouse this test owns outright, in its own bucket, removed on the way out."""
    name = tenants.stamped("e2edel")
    tenants.record(name, kind="warehouse")
    created = requests.post(f"{catalog}/management/v1/warehouses", json={"id": name, "project": PROJECT}, headers=_auth(), timeout=30)
    if created.status_code not in (200, 201, 409):
        pytest.skip(f"cannot provision a warehouse to delete ({created.status_code}): {created.text[:200]}")
    yield name
    _purge(catalog, name)


def _purge(catalog: str, name: str) -> None:
    """Remove the warehouse and its bucket, whichever of the two still exists.

    A 404 means that the record is gone and its bucket may not be. The warehouse is then created again over that bucket,
    so that a delete can purge it.
    """
    removed = requests.delete(f"{catalog}/management/v1/warehouses/{name}?cascade=true&purge_bucket=true&force=true", headers=_auth(), timeout=90)
    if removed.status_code == 200:
        tenants.forget(name)
        return
    again = requests.post(f"{catalog}/management/v1/warehouses", json={"id": name, "project": PROJECT, "bucket": name}, headers=_auth(), timeout=30)
    assert again.status_code in (200, 201, 409), (
        f"the fixture leaked bucket {name!r}: its re-register to purge it answered {again.status_code} {again.text[:300]}"
    )
    final = requests.delete(f"{catalog}/management/v1/warehouses/{name}?cascade=true&purge_bucket=true&force=true", headers=_auth(), timeout=90)
    assert final.status_code == 200, f"the fixture leaked bucket {name!r}: {final.status_code} {final.text[:300]}"
    tenants.forget(name)


#: What joins the segments of an id.
DELIM = "$"


def _empty_arrow_stream() -> bytes:
    return encode_arrow_stream(pa.schema([pa.field("id", pa.int64())]).empty_table())


def test_a_cascade_dropped_subtree_undrops_at_every_old_id(catalog: str, warehouse: str) -> None:
    """A namespace with a nested one, and a table in each, is dropped by one cascade and undropped by one call.

    Each table must come back at the location it had: one registered elsewhere would still answer a describe with 200.
    """
    leaf = f"e2eundrop{uuid.uuid4().hex[:6]}"
    top = f"{warehouse}{DELIM}{leaf}"
    child = f"{top}{DELIM}kids"
    namespaces = {top: [warehouse, leaf], child: [warehouse, leaf, "kids"]}
    for namespace_id, identifier in namespaces.items():
        made = requests.post(f"{catalog}/v1/namespace/{quote(namespace_id, safe='')}/create", json={"id": identifier}, headers=_auth(), timeout=30)
        assert made.status_code == 200, f"cannot create the subtree's namespace {namespace_id!r}: {made.status_code} {made.text[:300]}"

    tables = {f"{top}{DELIM}top_rows": [warehouse, leaf, "top_rows"], f"{child}{DELIM}kid_rows": [warehouse, leaf, "kids", "kid_rows"]}
    for table_id in tables:
        created = requests.post(
            f"{catalog}/v1/table/{quote(table_id, safe='')}/create",
            data=_empty_arrow_stream(),
            headers={**_auth(), "content-type": ARROW_STREAM_MEDIA_TYPE},
            timeout=60,
        )
        assert created.status_code == 200, f"cannot create {table_id!r} in the subtree: {created.status_code} {created.text[:300]}"

    try:
        before = {}
        for table_id, identifier in tables.items():
            described = requests.post(f"{catalog}/v1/table/{quote(table_id, safe='')}/describe", json={"id": identifier}, headers=_auth(), timeout=30)
            assert described.status_code == 200, f"{table_id!r} is not there before the drop: {described.status_code}"
            before[table_id] = described.json().get("location")
            assert before[table_id], f"{table_id!r} describes with no location, so recovery cannot be checked against one"

        dropped = requests.post(
            f"{catalog}/v1/namespace/{quote(top, safe='')}/drop", json={"id": namespaces[top], "behavior": "CASCADE"}, headers=_auth(), timeout=120
        )
        assert dropped.status_code == 200, f"the recoverable cascade did not run: {dropped.status_code} {dropped.text[:300]}"

        for namespace_id, identifier in namespaces.items():
            gone = requests.post(f"{catalog}/v1/namespace/{quote(namespace_id, safe='')}/describe", json={"id": identifier}, headers=_auth(), timeout=30)
            assert gone.status_code == 404, f"the cascade left namespace {namespace_id!r} resolvable ({gone.status_code}) — it dropped less than it claimed"
        for table_id, identifier in tables.items():
            gone = requests.post(f"{catalog}/v1/table/{quote(table_id, safe='')}/describe", json={"id": identifier}, headers=_auth(), timeout=30)
            assert gone.status_code == 404, f"the cascade left table {table_id!r} resolvable ({gone.status_code})"

        # The owner can read the deadline for undropping.
        queued = requests.get(f"{catalog}/management/v1/namespace/{quote(top, safe='')}/tasks", headers=_auth(), timeout=30)
        assert queued.status_code == 200, f"the trash door did not answer: {queued.status_code} {queued.text[:200]}"
        assert queued.json(), "a recoverable cascade queued no expiry, so the owner cannot see how long recovery is open"
        assert queued.json()[0].get("expires_at"), f"the queued entry names no deadline: {queued.text[:300]}"

        recovered = requests.post(f"{catalog}/management/v1/namespace/{quote(top, safe='')}/undrop", headers=_auth(), timeout=120)
        assert recovered.status_code == 200, f"the plural undrop failed: {recovered.status_code} {recovered.text[:400]}"

        for namespace_id, identifier in namespaces.items():
            back = requests.post(f"{catalog}/v1/namespace/{quote(namespace_id, safe='')}/describe", json={"id": identifier}, headers=_auth(), timeout=30)
            assert back.status_code == 200, f"namespace {namespace_id!r} did not come back at its old id: {back.status_code} {back.text[:300]}"
        for table_id, identifier in tables.items():
            back = requests.post(f"{catalog}/v1/table/{quote(table_id, safe='')}/describe", json={"id": identifier}, headers=_auth(), timeout=30)
            assert back.status_code == 200, f"table {table_id!r} did not come back at its old id: {back.status_code} {back.text[:300]}"
            assert back.json().get("location") == before[table_id], (
                f"{table_id!r} re-registered at {back.json().get('location')!r}, not at its pre-drop {before[table_id]!r} — "
                "the id resolves but not to the bytes it named"
            )

        # The listing shows that each table is back under the namespace that held it.
        for namespace_id, expected in ((top, "top_rows"), (child, "kid_rows")):
            listed = requests.get(f"{catalog}/v1/namespace/{quote(namespace_id, safe='')}/table/list", headers=_auth(), timeout=30)
            assert listed.status_code == 200, f"cannot list {namespace_id!r} after recovery: {listed.status_code}"
            assert expected in listed.json().get("tables", []), f"{namespace_id!r} came back without {expected!r}: {listed.text[:300]}"

        settled = requests.get(f"{catalog}/management/v1/namespace/{quote(top, safe='')}/tasks", headers=_auth(), timeout=30)
        assert settled.json() == [], f"the trash record survived the recovery it completed: {settled.text[:300]}"
    finally:
        # A failure above can leave the subtree in the trash, where a purging drop answers 404 and clears nothing. It is
        # undropped first, while its warehouse still exists: an undrop in a deleted warehouse is refused.
        requests.post(f"{catalog}/management/v1/namespace/{quote(top, safe='')}/undrop", headers=_auth(), timeout=120)
        # `purge` is a query parameter; the body's `mode` only says what to do about an absent namespace.
        purged = requests.post(
            f"{catalog}/v1/namespace/{quote(top, safe='')}/drop?purge=true",
            json={"id": namespaces[top], "behavior": "CASCADE"},
            headers=_auth(),
            timeout=120,
        )
        # The status alone is checked: a purge also revokes the grants, so a read of `tasks` after it answers 403.
        assert purged.status_code in (200, 404), f"the cleanup purge left the subtree in the trash: {purged.status_code} {purged.text[:300]}"
