"""The estate's OpenFGA store holds the authorization model of this checkout, without which its services refuse everything.

A Helm hook writes the model before new pods start (`chart/templates/openfga-model.yaml`). Any entry of the store's history
will do, since each service asks for the model its own image carries. OpenFGA adds an id and defaults to a stored
model, so the bodies are compared in a canonical form.
"""

import asyncio
import json
import os
import urllib.request
from typing import Any

import pytest
from credentials import Credential, credential_path
from liveness import skip_unless_live
from openfga_sdk import OpenFgaClient
from openfga_sdk.models.authorization_model import AuthorizationModel

from lakehouse.governed.auth.write_model import STORE_NAME, fga_headers, model_document, shape
from lakehouse.governed.fga_provision import ModelHistory, client_configuration, model_history, newest_store
from lakehouse.governed.fga_resilience import ONE_ATTEMPT


#: OpenFGA's address, scheme included.
FGA = os.environ.get("LANCE_E2E_FGA", "").rstrip("/")
#: The store the catalog is pinned to, or empty for the newest one of its name.
STORE = os.environ.get("LANCE_E2E_FGA_STORE_ID", "")
FGA_TOKEN_FILE = credential_path(Credential.FGA_TOKEN)

pytestmark = pytest.mark.e2e


def _get(path: str) -> dict[str, Any]:
    request = urllib.request.Request(f"{FGA}{path}", headers=fga_headers(FGA_TOKEN_FILE))  # noqa: S310 — in-cluster address from the runner
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read() or b"{}")


def _history(store: str) -> ModelHistory[AuthorizationModel]:
    """`store`'s models, read against this checkout's as every service reads them."""

    async def read() -> ModelHistory[AuthorizationModel]:
        async with OpenFgaClient(client_configuration(FGA, token_file=str(FGA_TOKEN_FILE), store_id=store)) as client:
            return await model_history(client, model_document(), retry=ONE_ATTEMPT)

    return asyncio.run(read())


@pytest.fixture(scope="module")
def held() -> tuple[str, ModelHistory[AuthorizationModel]]:
    """The store the estate uses, and its models. An OpenFGA with no such store fails, since every service would refuse."""
    if not FGA:
        pytest.skip("set LANCE_E2E_FGA (a deployed OpenFGA) — scripts/e2e_live.sh discovers it")
    skip_unless_live(f"{FGA}/stores", what="OpenFGA", probe=lambda _url, _timeout: _get("/stores"))
    stores = _get(f"/stores?name={STORE_NAME}").get("stores") or []
    named = newest_store(stores, STORE_NAME)
    store = STORE or (str(named["id"]) if named else "")
    if not store:
        pytest.fail(f"the deployed OpenFGA holds no store named {STORE_NAME!r} and none is pinned: the catalog never provisioned the estate's store")
    return store, _history(store)


def _absent(store: str, read: ModelHistory[AuthorizationModel]) -> str:
    """The failure message: which types and relations differ between the store's newest model and this checkout's."""
    if read.newest is None:
        return f"store {store} holds no authorization model at all: neither the `openfga-model` hook nor the catalog has written one"
    shipped, live = shape(model_document()), shape(read.newest.to_dict(serialize=True))
    missing = {t: sorted(set(rels) - set(live.get(t, []))) for t, rels in shipped.items() if set(rels) - set(live.get(t, []))}
    extra = {t: sorted(set(rels) - set(shipped.get(t, []))) for t, rels in live.items() if set(rels) - set(shipped.get(t, []))}
    names = (
        f"relations this repo's code checks that it cannot express: {missing}; relations it grants through that this repo no longer defines: {extra}"
        if missing or extra
        else "every type and relation name matches, so a rule differs under an unchanged name"
    )
    return (
        f"store {store} holds no model carrying this checkout's `model.json`, so every service built from it fails closed. "
        f"Against the newest model {read.newest.id}, {names}. The `openfga-model` hook and the catalog's boot each "
        "write a model the store lacks, so no release carrying this checkout has rolled, or its write failed"
    )


def test_the_store_holds_this_checkouts_model(held: tuple[str, ModelHistory[AuthorizationModel]]) -> None:
    store, read = held

    assert read.carrying is not None, _absent(store, read)
