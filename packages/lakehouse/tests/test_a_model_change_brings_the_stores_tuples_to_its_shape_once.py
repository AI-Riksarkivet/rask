"""A model change that leaves tuples the new model does not read is followed by code, not by a step at a door: the
estate's publisher of the model brings the store's tuples to the shape its image's model reads, once per store, and
records that in the store ([[LH-635]]).

Each boot is the publish path, `auth_lifespan.build_fga_client` as a `Publisher` naming the release's former lineage
account, against the pinned OpenFGA through a gateway that counts the tuple writes it forwards and, while armed, answers
the delete of a `governance_prober` tuple 503 as an OpenFGA that stopped answering does. A store holding the old
relations holds the model this image carries without the record's relation and with `estate#governance_prober` put
back, and the tuples that change left behind; a store created at this model holds none.
"""

import copy
import json
import threading
import uuid
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from lance_namespace import ServiceUnavailableError
from pydantic_settings import BaseSettings

from lakehouse.governed.auth.write_model import model_document
from lakehouse.governed.auth_lifespan import BootFailure, Publisher, build_fga_client
from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.settings import FgaSettings
from lakehouse.process.own_threads import ThreadSet
from tests.live_server import serve


ROOT = "estate:rask"
LINEAGE = user_object("kubernetes~system:serviceaccount:rask:rask-sa-lineage")
#: A client of the decision door that was also given the probe.
CLIENT = user_object("kubernetes~system:serviceaccount:notify:notifier")
OPERATOR = user_object("kubernetes~system:serviceaccount:rask:rask-operator")
ADMIN = user_object("dex~alice")

#: The grants on the root the model this image carries still gives, which no migration takes.
KEPT = {(CLIENT, "decider", ROOT), (OPERATOR, "operator", ROOT), (ADMIN, "admin", ROOT)}
LINEAGE_DECIDES = (LINEAGE, "decider", ROOT)
PROBES = {(LINEAGE, "governance_prober", ROOT), (CLIENT, "governance_prober", ROOT)}
MIGRATED = frozenset({"2026-12-03-lineage-account-leaves"})


class _ServiceSettings(FgaSettings, BaseSettings):
    """The FGA half the catalog mixes in, read from the environment as its pod reads it."""


class _Gateway:
    """What the gateway saw: each tuple write it forwarded, and whether it refuses a `governance_prober` delete."""

    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []
        self.armed = threading.Event()


@contextmanager
def _a_gateway(upstream: str) -> Generator[tuple[str, _Gateway]]:
    """A gateway in front of ``upstream`` that forwards every request, counting tuple writes and refusing while armed."""
    app, seen = FastAPI(), _Gateway()

    async def forwarded(request: Request, path: str) -> Response:
        body = await request.body()
        if request.method == "POST" and path.endswith("/write"):
            written = json.loads(body)
            deletes = (written.get("deletes") or {}).get("tuple_keys") or []
            if seen.armed.is_set() and any(key["relation"] == "governance_prober" for key in deletes):
                return Response(b'{"code":"internal_error","message":"unavailable"}', status_code=503, media_type="application/json")
            seen.writes.append(written)
        async with httpx.AsyncClient(timeout=10) as client:
            answered = await client.request(
                request.method, f"{upstream}/{path}", params=request.query_params, content=body, headers={"content-type": "application/json"}
            )
        return Response(answered.content, status_code=answered.status_code, media_type="application/json")

    @app.get("/{path:path}")
    async def read(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    @app.post("/{path:path}")
    async def write(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    with serve(app) as url:
        yield url, seen


def _model_with_the_old_relations() -> dict[str, Any]:
    """This image's model without the record's relation and with ``estate#governance_prober`` put back."""
    model = copy.deepcopy(model_document())
    model.pop("id", None)
    model["type_definitions"] = [definition for definition in model["type_definitions"] if definition["type"] != "tuple_migration"]
    estate = next(definition for definition in model["type_definitions"] if definition["type"] == "estate")
    restrictions = estate["metadata"]["relations"]
    del estate["relations"]["tuple_migration"], restrictions["tuple_migration"]
    estate["relations"]["governance_prober"] = {"this": {}}
    restrictions["governance_prober"] = {"directly_related_user_types": [{"type": "user"}]}
    return model


def _store(api: str, held: set[tuple[str, str, str]] | None) -> str:
    """A store of the test's own: at the model with the old relations holding ``held``, or, for ``None``, created empty."""
    store = httpx.post(f"{api}/stores", json={"name": f"estate-{uuid.uuid4().hex}"}, timeout=10).json()["id"]
    if held is not None:
        model = httpx.post(f"{api}/stores/{store}/authorization-models", json=_model_with_the_old_relations(), timeout=10).json()["authorization_model_id"]
        keys = [{"user": user, "relation": relation, "object": obj} for user, relation, obj in sorted(held)]
        written = httpx.post(f"{api}/stores/{store}/write", json={"writes": {"tuple_keys": keys}, "authorization_model_id": model}, timeout=10)
        assert written.status_code == 200, written.text
    return store


def _root(api: str, store: str) -> tuple[frozenset[str], set[tuple[str, str, str]]]:
    """The migrations the store records, and every other tuple on the root, read as an auditor reads them."""
    held: set[tuple[str, str, str]] = set()
    token = ""
    while True:
        page = httpx.post(f"{api}/stores/{store}/read", json={"tuple_key": {"object": ROOT}, "continuation_token": token}, timeout=10).json()
        held |= {(t["key"]["user"], t["key"]["relation"], t["key"]["object"]) for t in page["tuples"]}
        token = page.get("continuation_token") or ""
        if not token:
            break
    records = frozenset(user.partition(":")[2] for user, relation, _ in held if relation == "tuple_migration")
    return records, {found for found in held if found[1] != "tuple_migration"}


async def _booted(settings: _ServiceSettings, threads: ThreadSet, lineage: str | None) -> bool:
    """Whether the catalog's publish path, naming ``lineage`` as the former lineage account, built its client; a boot
    OpenFGA stopped answering ends unbuilt."""
    publisher = Publisher(store_work=nullcontext, lineage_account=lineage)
    try:
        client = await build_fga_client(settings, service="catalog", threads=threads, model_role=publisher, on_failure=BootFailure.CRASH)
    except ServiceUnavailableError:
        return False
    if client is None:
        return False
    await client.close()
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "lineage", "after_the_refused_boot", "after_the_migration"),
    [
        # The refused boot stops the migration between its two deletes: no record, and the probes found again. The client
        # holding both the probe and `decider` keeps its `decider`.
        pytest.param(
            {LINEAGE_DECIDES, *PROBES, *KEPT},
            LINEAGE,
            (False, frozenset(), {*PROBES, *KEPT}),
            KEPT,
            id="a-store-holding-the-old-relations",
        ),
        # The lineage account's probe was revoked before the upgrade: it is named all the same, and loses `decider`.
        pytest.param(
            {LINEAGE_DECIDES, (CLIENT, "governance_prober", ROOT), *KEPT},
            LINEAGE,
            (False, frozenset(), {(CLIENT, "governance_prober", ROOT), *KEPT}),
            KEPT,
            id="a-lineage-account-whose-probe-was-revoked",
        ),
        # Nothing to rewrite: each migration runs, finds nothing, and is recorded at the first boot, also where the
        # publisher names no lineage account and the migration skips taking its `decider`.
        pytest.param(None, None, (True, MIGRATED, set()), set(), id="a-store-created-at-this-model"),
    ],
)
async def test_the_publisher_brings_the_stores_tuples_to_its_model_once_and_records_it(
    openfga: Any,  # the root conftest's OpenFgaServer, which no plain module holds
    monkeypatch: pytest.MonkeyPatch,
    own_threads: ThreadSet,
    held: set[tuple[str, str, str]] | None,
    lineage: str | None,
    after_the_refused_boot: tuple[bool, frozenset[str], set[tuple[str, str, str]]],
    after_the_migration: set[tuple[str, str, str]],
) -> None:
    store = _store(openfga.url, held)
    with _a_gateway(openfga.url) as (api, gateway):
        monkeypatch.setenv("RASK_FGA_ENABLED", "true")
        monkeypatch.setenv("RASK_FGA_API_URL", api)
        monkeypatch.setenv("RASK_FGA_STORE_ID", store)
        monkeypatch.delenv("RASK_FGA_TOKEN_FILE", raising=False)
        settings = _ServiceSettings()

        gateway.armed.set()
        refused = (await _booted(settings, own_threads, lineage), *_root(openfga.url, store))
        gateway.armed.clear()
        finished = (await _booted(settings, own_threads, lineage), *_root(openfga.url, store))
        written_before_again = len(gateway.writes)
        again = await _booted(settings, own_threads, lineage)

    assert (refused, finished, again, gateway.writes[written_before_again:]) == (after_the_refused_boot, (True, MIGRATED, after_the_migration), True, [])
