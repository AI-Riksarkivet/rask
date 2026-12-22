"""Grant one person `owner` on the estate's warehouse in a Dagger lane's OpenFGA.

A lane runs no chart, so nothing grants the estate's first owner, and without one nobody can create a namespace.

Usage: `lane_estate_owner.py <principal>`, after the lane's catalog has made its store.

Environment:
    LANCE_E2E_FGA        OpenFGA's address
    RASK_FGA_TOKEN_FILE  the token it admits, unset when it admits anyone
"""

import os
import sys

import httpx

from lakehouse.governed.auth.write_model import STORE_NAME, fga_headers
from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.fga_provision import newest_store
from lakehouse.governed.settings import FgaSettings


def main(principal: str) -> int:
    api = os.environ["LANCE_E2E_FGA"].rstrip("/")
    headers = fga_headers(os.environ.get("RASK_FGA_TOKEN_FILE", ""))
    warehouse = FgaSettings.fga_default_warehouse_object
    stores = httpx.get(f"{api}/stores", params={"name": STORE_NAME}, headers=headers, timeout=10).raise_for_status().json().get("stores", [])
    store = newest_store(stores, STORE_NAME)
    if store is None:
        print(f"the OpenFGA at {api} holds no store named {STORE_NAME!r}: the catalog has not booted", file=sys.stderr)
        return 1
    owner = {"user": user_object(principal), "relation": "owner", "object": warehouse}
    # OpenFGA answers a duplicate and an invalid tuple with the same code, so the server is told to ignore the duplicate.
    writes = {"tuple_keys": [owner], "on_duplicate": "ignore"}
    httpx.post(f"{api}/stores/{store['id']}/write", headers=headers, json={"writes": writes}, timeout=10).raise_for_status()
    print(f"seeded {owner['user']} owner on {warehouse}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
