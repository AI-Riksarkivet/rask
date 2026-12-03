#!/usr/bin/env python3
"""Governance demo — narrate the lance-ns dataops/governance loop end to end.

A runnable story (not just a smoke test): it drives the full governance stack and prints,
step by step, how the three axes meet on one identity (``table:<id>``):

  who-may   (OpenFGA)      — alice owns what she creates; bob, with no grant, is denied
  what/when (Lance)        — the raw/cleaned tables are real Lance datasets
  how/who   (OpenLineage)  — the catalog records alice as the *verified* creator; a promote
                             run's commit links cleaned ← raw (the catalog's provenance)

Run it through the stack that already exists: `dagger call governance-chain --demo`.
Or, against a stack you stood up yourself:

    uv run scripts/governance_demo.py

Config via env (defaults target the local governance stack):
    CATALOG_URL   (default http://localhost:2333)
    DEX_URL       (default http://localhost:5556/dex)
    DEX_CLIENT_SECRET  the confidential sign-in client `rask-web`'s secret (default the dev Dex's, `lance-catalog-secret`)
    ESTATE_WAREHOUSE   the warehouse the demo's namespace is created in (default the estate's own, `lance_catalog`)

Exits non-zero if any governance invariant does not hold.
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
#: Every name's first segment is its warehouse; the estate's own is the id of the catalog's RASK_FGA_DEFAULT_WAREHOUSE_OBJECT.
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
    """The principal the catalog keys this bearer on (`<idp-id>~<user id>`, [[LH-063]])."""
    resp = requests.get(f"{CATALOG}/management/v1/me", headers={"Authorization": f"Bearer {tok}"}, timeout=10)
    resp.raise_for_status()
    return str(resp.json()["sub"])


def ipc(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    """GET + parse JSON, degrading to ``{}`` on any transport/non-JSON error (clean poll failure).

    The catalog's reads are governed per table where its auth is on, so a caller forwards the reader's bearer.
    """
    try:
        return requests.get(url, headers=headers, timeout=10).json()
    except requests.RequestException, ValueError:
        return {}


def poll(fn: Callable[[], object], want: object, *, tries: int = 20, delay: float = 0.5) -> object:
    """Poll ``fn`` until it equals ``want`` (the commit feed is written after the commit) or give up."""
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
    """A create carrying no token is refused 401."""
    step("who-may: anonymous create is rejected (OIDC enforced)")
    anon = requests.post(f"{CATALOG}/v1/namespace/{ns}/create", json={}, timeout=10)
    check(anon.status_code == 401, f"anon create namespace -> {anon.status_code} (want 401)")


def _alice_creates_raw(ns: str, raw: str, ah: dict[str, str]) -> None:
    """Alice creates the namespace and its raw table, and owns both."""
    step("alice creates a namespace + a raw Lance table (she becomes its owner)")
    r = requests.post(f"{CATALOG}/v1/namespace/{ns}/create", headers=ah, json={}, timeout=10)
    check(r.status_code == 200, f"alice create namespace -> {r.status_code} (want 200)")
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "kind": ["a", "b", "c"]})
    r = requests.post(f"{CATALOG}/v1/table/{raw}/create", headers={**ah, **ARROW}, data=ipc(rows), timeout=30)
    check(r.status_code == 200, f"alice create {raw} -> {r.status_code} (want 200)")


def _only_the_owner_reads_raw(raw: str, ah: dict[str, str], bh: dict[str, str]) -> None:
    """Bob, holding no grant, is refused the table's metadata; alice, its owner, reads it."""
    step("who-may: bob holds no grant, so he cannot even read the table's metadata")
    r = requests.post(f"{CATALOG}/v1/table/{raw}/describe", headers=bh, timeout=10)
    check(r.status_code == 403, f"bob describe {raw} -> {r.status_code} (want 403)")
    r = requests.post(f"{CATALOG}/v1/table/{raw}/describe", headers=ah, timeout=10)
    check(r.status_code == 200, f"alice describe {raw} -> {r.status_code} (want 200, cascade from owner)")


def _author_sub(event: object) -> str | None:
    """The verified author's ``sub`` an event's ``rask_author`` facet carries, on its run or on its dataset, or ``None``.

    ``sub`` alone: the facet's ``name`` and the standard ``ownership`` facet are a producer's claim, and the demo checks
    the author the catalog verified.
    """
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
    """The catalog's commit feed names alice, whose token the catalog verified, as an author of the create."""
    step("how/who: the catalog (which verified alice's token) announced her as the author of the create")

    def raw_authors() -> set[str | None]:
        rows = get_json(f"{CATALOG}/management/v1/commit-events?table={raw}&limit=500", ah).get("events", [])
        return {_author_sub(row["event"].get("data")) for row in rows}

    recorded = poll(lambda: alice_sub in raw_authors(), True)
    check(recorded is True, f"commit feed authors of {raw} = {raw_authors()} (want {alice_sub} among them)")


def _a_job_promotes_raw_to_cleaned(raw: str, cleaned: str, *, ah: dict[str, str]) -> None:
    """A pipeline job writes cleaned through the catalog's create door, naming its run and raw as its input."""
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
    """The catalog's downstream door names cleaned among the tables written from raw."""
    step("how: cleaned is derived from raw (the catalog's provenance, kept with the commit)")
    down = [table["name"] for table in get_json(f"{CATALOG}/management/v1/table/{raw}/downstream", ah).get("tables", [])]
    check(down == [cleaned], f"downstream({raw}) = {down} (want [{cleaned}])")


if __name__ == "__main__":
    sys.exit(main())
