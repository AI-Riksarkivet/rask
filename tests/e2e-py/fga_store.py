"""The tuples the catalog's OpenFGA store holds, read directly, since no catalog door lists them to a tenant.

The store is `LANCE_E2E_FGA_STORE_ID` where the run names one, else the newest of its name, as every service picks it.
"""

import os
from typing import Any

import requests
from credentials import Credential, credential_path

from lakehouse.governed.auth.write_model import STORE_NAME, fga_headers
from lakehouse.governed.fga_provision import newest_store


FGA = os.environ.get("LANCE_E2E_FGA", "").rstrip("/")
FGA_STORE = os.environ.get("LANCE_E2E_FGA_STORE_ID", "")
FGA_TOKEN_FILE = credential_path(Credential.FGA_TOKEN)


def _store() -> tuple[dict[str, str], str]:
    """The headers and the id of the catalog's OpenFGA store."""
    assert FGA, "set LANCE_E2E_FGA: this claim is about the tuples the store holds"
    headers = fga_headers(FGA_TOKEN_FILE)
    named = newest_store(requests.get(f"{FGA}/stores", params={"name": STORE_NAME}, headers=headers, timeout=10).json().get("stores") or [], STORE_NAME)
    store = FGA_STORE or (str(named["id"]) if named else "")
    assert store, f"the OpenFGA at {FGA} holds no store named {STORE_NAME!r}"
    return headers, store


def read(**query: object) -> list[dict[str, Any]]:
    """Every tuple the store answers `query` with, across every page of the read."""
    headers, store = _store()
    tuples: list[dict[str, Any]] = []
    continuation = ""
    while True:
        body: dict[str, Any] = {**query, "page_size": 100, **({"continuation_token": continuation} if continuation else {})}
        answer = requests.post(f"{FGA}/stores/{store}/read", headers=headers, json=body, timeout=10)
        assert answer.status_code == 200, answer.text
        page = answer.json()
        tuples += page.get("tuples") or []
        continuation = page.get("continuation_token") or ""
        if not continuation:
            return tuples


def tuples_on(obj: str) -> frozenset[tuple[str, str, str]]:
    """Each tuple the store holds on `obj`, as `(user, relation, timestamp)`.

    The timestamp tells a tuple deleted and written again from one left alone.
    """
    return frozenset((held["key"]["user"], held["key"]["relation"], held["timestamp"]) for held in read(tuple_key={"object": obj}))
