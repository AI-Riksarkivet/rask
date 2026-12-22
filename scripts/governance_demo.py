#!/usr/bin/env python3
"""Walk through the catalog's governance and print each step: who may read, who wrote, and what a table came from.

Run it on a stack of its own with `dagger call governance-chain --demo`, or on a running one with
`uv run scripts/governance_demo.py`. It exits 1 when a check fails.

Environment:
    CATALOG_URL        default http://localhost:2333
    DEX_URL            default http://localhost:5556/dex
    DEX_CLIENT_SECRET  the secret of the sign-in client `rask-web`, default the development Dex's
    ESTATE_WAREHOUSE   the warehouse the demo's namespace is created in, default `lance_catalog`
"""

import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from typing import Final

import pyarrow as pa
import requests

from lakehouse.events.lineage_events import AUTHOR_FACET


CATALOG = os.environ.get("CATALOG_URL", "http://localhost:2333").rstrip("/")
DEX = os.environ.get("DEX_URL", "http://localhost:5556/dex").rstrip("/")
DEX_CLIENT_SECRET = os.environ.get("DEX_CLIENT_SECRET", "lance-catalog-secret")
#: The first segment of every name is its warehouse.
ESTATE_WAREHOUSE = os.environ.get("ESTATE_WAREHOUSE", "lance_catalog")
ARROW: Final = frozendict({"content-type": "application/vnd.apache.arrow.stream"})
GREEN, RED, BOLD, RESET = "\033[32m", "\033[31m", "\033[1m", "\033[0m"

_failures = 0


def step(msg: str) -> None:
    print(f"\n{BOLD}== {msg}{RESET}")


def check(ok: bool, msg: str) -> None:
    global _failures
    print(f"  {GREEN + 'ok  ' if ok else RED + 'FAIL'}{RESET} {msg}")
    if not ok:
        _failures += 1


def token(username: str) -> str:
    resp = requests.post(
        f"{DEX}/token",
        data={
            "grant_type": "password",
            "client_id": "rask-web",
            "client_secret": DEX_CLIENT_SECRET,
            "username": username,
            "password": "password",
            "scope": "openid federated:id audience:server:client_id:rask-lakehouse",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["id_token"]


def sub_of(tok: str) -> str:
    """The principal the catalog knows this bearer by."""
    resp = requests.get(f"{CATALOG}/management/v1/me", headers={"Authorization": f"Bearer {tok}"}, timeout=10)
    resp.raise_for_status()
    return str(resp.json()["sub"])


def ipc(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    """The JSON a GET answers, or `{}` when the request fails or the body is not JSON, so a poll goes on."""
    try:
        return requests.get(url, headers=headers, timeout=10).json()
    except requests.RequestException, ValueError:
        return {}


def poll(fn: Callable[[], object], want: object, *, tries: int = 20, delay: float = 0.5) -> object:
    """Call `fn` until it answers `want` or the tries run out, and return its last answer."""
    last: object = None
    for _ in range(tries):
        last = fn()
        if last == want:
            return last
        time.sleep(delay)
    return last


def main() -> int:
    ns = f"{ESTATE_WAREHOUSE}$demo{os.getpid()}"
    raw, cleaned = f"{ns}$raw$events", f"{ns}$cleaned$events"

    step("Tokens from Dex (the IdP)")
    alice, bob = token("alice@example.com"), token("bob@example.com")
    alice_sub = sub_of(alice)
    ah, bh = {"Authorization": f"Bearer {alice}"}, {"Authorization": f"Bearer {bob}"}
    print(f"  alice sub = {alice_sub}")

    _anonymous_create_is_refused(ns)
    _alice_creates_raw(ns, raw, ah)
    _only_the_owner_reads_raw(raw, ah, bh)
    _the_create_is_authored_by_alice(raw, ah, alice_sub)
    _a_job_promotes_raw_to_cleaned(raw, cleaned, ah=ah)
    _cleaned_derives_from_raw(raw, cleaned, ah)

    summary = f"{RED}{_failures} check(s) FAILED{RESET}" if _failures else f"{GREEN}ALL GOVERNANCE INVARIANTS HELD{RESET}"
    print(f"\n{summary}")
    return 1 if _failures else 0


def _anonymous_create_is_refused(ns: str) -> None:
    step("who-may: anonymous create is rejected (OIDC enforced)")
    anon = requests.post(f"{CATALOG}/v1/namespace/{ns}/create", json={}, timeout=10)
    check(anon.status_code == 401, f"anon create namespace -> {anon.status_code} (want 401)")


def _alice_creates_raw(ns: str, raw: str, ah: dict[str, str]) -> None:
    step("alice creates a namespace + a raw Lance table (she becomes its owner)")
    r = requests.post(f"{CATALOG}/v1/namespace/{ns}/create", headers=ah, json={}, timeout=10)
    check(r.status_code == 200, f"alice create namespace -> {r.status_code} (want 200)")
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "kind": ["a", "b", "c"]})
    r = requests.post(f"{CATALOG}/v1/table/{raw}/create", headers={**ah, **ARROW}, data=ipc(rows), timeout=30)
    check(r.status_code == 200, f"alice create {raw} -> {r.status_code} (want 200)")


def _only_the_owner_reads_raw(raw: str, ah: dict[str, str], bh: dict[str, str]) -> None:
    step("who-may: bob holds no grant, so he cannot even read the table's metadata")
    r = requests.post(f"{CATALOG}/v1/table/{raw}/describe", headers=bh, timeout=10)
    check(r.status_code == 403, f"bob describe {raw} -> {r.status_code} (want 403)")
    r = requests.post(f"{CATALOG}/v1/table/{raw}/describe", headers=ah, timeout=10)
    check(r.status_code == 200, f"alice describe {raw} -> {r.status_code} (want 200, cascade from owner)")


def _author_sub(event: object) -> str | None:
    """The `sub` of an event's author facet, or None. Only `sub` is verified: the facet's `name` is the producer's claim."""
    if not isinstance(event, dict):
        return None
    for holder in (event.get("run"), event.get("dataset")):
        facets = holder.get("facets") if isinstance(holder, dict) else None
        author = facets.get(AUTHOR_FACET) if isinstance(facets, dict) else None
        sub = author.get("sub") if isinstance(author, dict) else None
        if isinstance(sub, str) and sub.strip():
            return sub
    return None


def _the_create_is_authored_by_alice(raw: str, ah: dict[str, str], alice_sub: str) -> None:
    step("how/who: the catalog (which verified alice's token) announced her as the author of the create")

    def raw_authors() -> set[str | None]:
        rows = get_json(f"{CATALOG}/management/v1/commit-events?table={raw}&limit=500", ah).get("events", [])
        return {_author_sub(row["event"].get("data")) for row in rows}

    recorded = poll(lambda: alice_sub in raw_authors(), True)
    check(recorded is True, f"commit feed authors of {raw} = {raw_authors()} (want {alice_sub} among them)")


def _a_job_promotes_raw_to_cleaned(raw: str, cleaned: str, *, ah: dict[str, str]) -> None:
    step("a pipeline job promotes raw -> cleaned, naming its run and the input it read")
    run = {
        "x-rask-run-id": str(uuid.uuid4()),
        "x-rask-job-namespace": "pipeline",
        "x-rask-job": "promote_raw_to_cleaned",
        "x-rask-inputs": json.dumps([{"table": raw.split("$"), "version": 1}]),
    }
    rows = pa.table({"id": pa.array([1, 2], pa.int64()), "kind": ["a", "b"]})
    r = requests.post(f"{CATALOG}/v1/table/{cleaned}/create", headers={**ah, **ARROW, **run}, data=ipc(rows), timeout=30)
    check(r.status_code == 200, f"promote into {cleaned} -> {r.status_code} (want 200)")


def _cleaned_derives_from_raw(raw: str, cleaned: str, ah: dict[str, str]) -> None:
    step("how: cleaned is derived from raw (the catalog's provenance, kept with the commit)")
    down = [table["name"] for table in get_json(f"{CATALOG}/management/v1/table/{raw}/downstream", ah).get("tables", [])]
    check(down == [cleaned], f"downstream({raw}) = {down} (want [{cleaned}])")


if __name__ == "__main__":
    sys.exit(main())
