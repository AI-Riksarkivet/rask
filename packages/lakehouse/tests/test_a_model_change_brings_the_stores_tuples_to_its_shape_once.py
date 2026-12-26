"""When a new authorization model no longer reads some tuples, the catalog's boot rewrites them, once per store.

The store records each migration it has had. A boot that OpenFGA stops answering part way records nothing, and the next
one finishes the work.
"""

import copy
import json
import threading
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from itertools import batched
from typing import Any

import httpx
import pytest
from fastapi import Response
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from pydantic_settings import BaseSettings

from lakehouse.governed.auth import tuple_migrations
from lakehouse.governed.auth.write_model import model_document
from lakehouse.governed.auth_lifespan import BootFailure, Publisher, build_fga_client
from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.fga_writes import TUPLES_PER_WRITE
from lakehouse.governed.settings import FgaSettings
from lakehouse.process.own_threads import ThreadSet
from tests.forwarding_gateway import forwarding_gateway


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
#: A migration after the store's real ones, which changes nothing: it runs only once those before it are recorded.
LATER = "2099-12-31-a-later-migration"
LINKED = "2026-12-26-a-project-names-its-warehouses"
MIGRATED = frozenset({"2026-12-03-lineage-account-leaves", LINKED, LATER})


async def _changes_nothing(_client: OpenFgaClient, _inputs: tuple_migrations.MigrationInputs) -> tuple_migrations.MigrationOutcome:
    return tuple_migrations.MigrationOutcome(changed=0)


class _ServiceSettings(FgaSettings, BaseSettings):
    """The FGA half the catalog mixes in, read from the environment as its pod reads it."""


class _Gateway:
    """What the gateway saw: each tuple write it forwarded. While armed, it answers a write `refuses` names 503."""

    def __init__(self, refuses: Callable[[dict[str, Any]], bool]) -> None:
        self.writes: list[dict[str, Any]] = []
        self.armed = threading.Event()
        self._refuses = refuses

    async def before(self, method: str, path: str, body: bytes) -> Response | None:
        """Note each tuple write, or answer it in OpenFGA's place."""
        if method == "POST" and path.endswith("/write"):
            written = json.loads(body)
            if self.armed.is_set() and self._refuses(written):
                return Response(b'{"code":"internal_error","message":"unavailable"}', status_code=503, media_type="application/json")
            self.writes.append(written)
        return None


def _takes_a_probe(written: dict[str, Any]) -> bool:
    return any(key["relation"] == "governance_prober" for key in (written.get("deletes") or {}).get("tuple_keys") or [])


def _model_with_the_old_relations() -> dict[str, Any]:
    """This image's model without the relation migrations are recorded under, and with `estate#governance_prober` put back."""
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
    """A store of the test's own: at the model with the old relations holding `held`, or, for `None`, created empty."""
    store = httpx.post(f"{api}/stores", json={"name": f"estate-{uuid.uuid4().hex}"}, timeout=10).json()["id"]
    if held is not None:
        model = httpx.post(f"{api}/stores/{store}/authorization-models", json=_model_with_the_old_relations(), timeout=10).json()["authorization_model_id"]
        keys = [{"user": user, "relation": relation, "object": obj} for user, relation, obj in sorted(held)]
        for batch in batched(keys, TUPLES_PER_WRITE, strict=False):
            _write(api, store, model, *batch)
    return store


def _write(api: str, store: str, model: str, *keys: dict[str, str]) -> None:
    written = httpx.post(f"{api}/stores/{store}/write", json={"writes": {"tuple_keys": keys}, "authorization_model_id": model}, timeout=10)
    assert written.status_code == 200, written.text


def _stored(api: str, store: str) -> tuple[frozenset[str], set[tuple[str, str, str]]]:
    """The migrations the store records, and every other tuple it holds, read as an auditor reads them."""
    held: set[tuple[str, str, str]] = set()
    token = ""
    while True:
        page = httpx.post(f"{api}/stores/{store}/read", json={"continuation_token": token}, timeout=10).json()
        held |= {(t["key"]["user"], t["key"]["relation"], t["key"]["object"]) for t in page["tuples"]}
        token = page.get("continuation_token") or ""
        if not token:
            break
    records = frozenset(user.partition(":")[2] for user, relation, _ in held if relation == "tuple_migration")
    return records, {found for found in held if found[1] != "tuple_migration"}


async def _booted(settings: _ServiceSettings, threads: ThreadSet, lineage: str | None) -> bool:
    """Whether the catalog's publish path, naming `lineage` as the former lineage account, built its client; a boot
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


def _settings_on(monkeypatch: pytest.MonkeyPatch, api: str, store: str) -> _ServiceSettings:
    monkeypatch.setenv("RASK_FGA_ENABLED", "true")
    monkeypatch.setenv("RASK_FGA_API_URL", api)
    monkeypatch.setenv("RASK_FGA_STORE_ID", store)
    monkeypatch.delenv("RASK_FGA_TOKEN_FILE", raising=False)
    return _ServiceSettings()


#: What one boot leaves: whether it built its client, the migrations the store records, every other tuple.
type _Boot = tuple[bool, frozenset[str], set[tuple[str, str, str]]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "lineages", "boots"),
    [
        # The refused boot stops the migration between its two deletes: no record, and the probes found again. The client
        # holding both the probe and `decider` keeps its `decider`.
        pytest.param(
            {LINEAGE_DECIDES, *PROBES, *KEPT},
            (LINEAGE, LINEAGE),
            [(False, frozenset(), {*PROBES, *KEPT}), (True, MIGRATED, KEPT), (True, MIGRATED, KEPT)],
            id="a-store-holding-the-old-relations",
        ),
        # The lineage account's probe was revoked before the upgrade: it is named all the same, and loses `decider`.
        pytest.param(
            {LINEAGE_DECIDES, (CLIENT, "governance_prober", ROOT), *KEPT},
            (LINEAGE, LINEAGE),
            [(False, frozenset(), {(CLIENT, "governance_prober", ROOT), *KEPT}), (True, MIGRATED, KEPT), (True, MIGRATED, KEPT)],
            id="a-lineage-account-whose-probe-was-revoked",
        ),
        # A publisher naming no lineage account takes the probes and not `decider`, records nothing and runs no later
        # migration; the first boot whose publisher names the account takes it, records the migration, then runs the rest.
        pytest.param(
            {LINEAGE_DECIDES, (CLIENT, "governance_prober", ROOT), *KEPT},
            (None, None),
            [
                (False, frozenset(), {LINEAGE_DECIDES, (CLIENT, "governance_prober", ROOT), *KEPT}),
                (True, frozenset(), {LINEAGE_DECIDES, *KEPT}),
                (True, MIGRATED, KEPT),
            ],
            id="a-publisher-naming-no-lineage-account",
        ),
        # Nothing to rewrite: each migration runs, finds nothing, and is recorded at the first boot.
        pytest.param(None, (LINEAGE, LINEAGE), [(True, MIGRATED, set())] * 3, id="a-store-created-at-this-model"),
    ],
)
async def test_the_publisher_brings_the_stores_tuples_to_its_model_once_and_records_it(
    openfga: Any,  # the root conftest's OpenFgaServer, which no plain module holds
    monkeypatch: pytest.MonkeyPatch,
    own_threads: ThreadSet,
    held: set[tuple[str, str, str]] | None,
    lineages: tuple[str | None, str | None],
    boots: list[_Boot],
) -> None:
    """Boots, in order: one OpenFGA stops answering, one with the same publisher, one whose publisher names the lineage
    account, and a last that finds nothing to write."""
    later = tuple_migrations.TupleMigration(id=LATER, model_change="none: a migration after the store's real one", run=_changes_nothing)
    monkeypatch.setattr(tuple_migrations, "MIGRATIONS", (*tuple_migrations.MIGRATIONS, later))
    store = _store(openfga.url, held)
    gateway = _Gateway(_takes_a_probe)
    with forwarding_gateway(openfga.url, before=gateway.before) as api:
        settings = _settings_on(monkeypatch, api, store)

        gateway.armed.set()
        seen = [(await _booted(settings, own_threads, lineages[0]), *_stored(openfga.url, store))]
        gateway.armed.clear()
        seen += [(await _booted(settings, own_threads, lineage), *_stored(openfga.url, store)) for lineage in (lineages[1], LINEAGE)]
        written_before_again = len(gateway.writes)
        again = await _booted(settings, own_threads, LINEAGE)

    assert (seen, again, gateway.writes[written_before_again:]) == (boots, True, [])


@pytest.mark.asyncio
async def test_a_project_comes_to_name_each_warehouse_that_names_it_though_a_boot_stopped_half_way(
    openfga: Any, monkeypatch: pytest.MonkeyPatch, own_threads: ThreadSet
) -> None:
    """The store holds more warehouses than one write takes. The first boot is stopped after its first write."""
    warehouses = [f"warehouse:wh-{number:03}" for number in range(102)]
    links = {(warehouse, "child", "project:acme") for warehouse in warehouses}
    held = {("project:acme", "project", warehouse) for warehouse in warehouses} | {("project:acme", "project", "role:acme/readers"), (ADMIN, "admin", ROOT)}

    def _writes_the_last_link(written: dict[str, Any]) -> bool:
        return any(key["user"] == warehouses[-1] for key in (written.get("writes") or {}).get("tuple_keys") or [])

    store = _store(openfga.url, held)
    gateway = _Gateway(_writes_the_last_link)
    with forwarding_gateway(openfga.url, before=gateway.before) as api:
        settings = _settings_on(monkeypatch, api, store)
        model = httpx.post(f"{openfga.url}/stores/{store}/authorization-models", json=model_document(), timeout=10).json()["authorization_model_id"]
        _write(openfga.url, store, model, {"user": warehouses[0], "relation": "child", "object": "project:acme"})

        gateway.armed.set()
        stopped = await _booted(settings, own_threads, LINEAGE)
        recorded, half_way = _stored(openfga.url, store)
        gateway.armed.clear()
        finished = await _booted(settings, own_threads, LINEAGE)
        written = [key["user"] for write in gateway.writes for key in (write.get("writes") or {}).get("tuple_keys") or [] if key["relation"] == "child"]

    assert (stopped, recorded, len(half_way & links)) == (False, MIGRATED - {LATER, LINKED}, 101)
    assert (finished, *_stored(openfga.url, store)) == (True, MIGRATED - {LATER}, held | links)
    assert sorted(written) == warehouses[1:], "a link that stood was written again"
