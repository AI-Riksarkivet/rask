"""[[LH-495]] A namespace cascade revokes a grant only once its object is gone, and finishes what a failed deregister left.

`POST /v1/namespace/{id}/drop` with `behavior=Cascade` destroys its subtree bottom-up itself, because the `dir`
backend's drop is Restrict (#117), so it is not atomic. A deregister that fails while its table's row still stands stops
the cascade with the tables before it destroyed and the rest standing; the re-issue that finishes it lists only what
still stands, so a grant or a policy left on a table the first attempt destroyed has nothing left to name it but the
namespace's own `child` edge. A deregister whose answer is lost after the row went leaves a table the cascade can no
longer describe: its bytes are deleted in place ([[LH-532]]), so the first call finishes. Either way grants and policies
are ended only once the tables are gone, and each destroyed table's location is free again. A table in the trash is not
destroyed by the cascade, and keeps its grants for an undrop into the namespace created again. A table no row identifies
holds nothing to end, so the cascade detaches it, as the estate admin's deregister does, rather than refuse the drop.

The catalog as deployed over a real `dir` namespace on pylance, a loopback Dex signing alice in and a real OpenFGA on a
store of the test's own holding what the doors seed and revoke, and a backend whose second deregister fails once, before
or after the row goes. alice may create a namespace in the estate's warehouse and owns what she creates.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from lance_namespace import DeregisterTableRequest, DeregisterTableResponse, LanceNamespace, ServiceUnavailableError

from catalog.api import owed_steps
from catalog.api.dependencies import get_control_emitter, get_namespace
from catalog.api.ticks import Tick
from catalog.core.config import get_settings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import StorageOptions
from maintenance.services.purge import objects_held
from tests import seeding
from tests.app_state import app_of
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, GovernedCatalog
from tests.postgres_server import PostgresDatabase


class _SecondDeregisterFails:
    """The real namespace backend, whose second deregister fails to answer once: before the row goes, or after it."""

    def __init__(self, real: LanceNamespace, *, row_goes: bool) -> None:
        self._real = real
        self._row_goes = row_goes
        self.deregisters = 0

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 — every other operation is the real backend's
        return getattr(self._real, name)

    def deregister_table(self, request: DeregisterTableRequest) -> DeregisterTableResponse:
        self.deregisters += 1
        if self.deregisters != 2:
            return self._real.deregister_table(request)
        if self._row_goes:
            self._real.deregister_table(request)
        raise ServiceUnavailableError("the object store did not answer")


@pytest.fixture
def governed(governed_catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch) -> GovernedCatalog:
    """The catalog as deployed with recoverable drops, as alice, who owns the estate's warehouse: she creates a namespace
    in it, and purging inside its recovery window is its owner's."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    get_settings.cache_clear()
    governed_catalog.store.write((governed_catalog.person("alice"), "owner", GovernedCatalog.ESTATE))
    governed_catalog.act_as("alice")
    return governed_catalog


def _ok(client: TestClient, path: str, **kwargs: Any) -> None:  # noqa: ANN401 — the request's own keywords
    answer = client.post(path, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.text}"


def _uuid(client: TestClient, kind: str, name: str) -> str:
    """The uuid the catalog minted for the table or namespace ``name``, which its grants and records are keyed by (ADR 0173 §8)."""
    answer = client.post(f"/v1/{kind}/{name}/describe", json={})
    assert answer.status_code == 200, answer.text
    return str(answer.json()["properties"][UUID_PROPERTY])


@pytest.mark.parametrize(
    "row_goes",
    [
        pytest.param(False, id="a-reissue-finishes-a-cascade-a-failed-deregister-stopped"),
        pytest.param(True, id="a-lost-answer-is-finished-in-place"),
    ],
)
def test_a_finished_cascade_leaves_a_destroyed_tables_grants_to_its_release_and_its_bytes_to_the_purge(
    governed: GovernedCatalog, catalog_database: PostgresDatabase, row_goes: bool
) -> None:
    real_ns_client = governed.client
    _ok(real_ns_client, "/v1/namespace/lance_catalog$db/create", json={})
    tables = ["lance_catalog$db$a", "lance_catalog$db$b", "lance_catalog$db$c"]
    for table in [*tables, "lance_catalog$db$t"]:
        _ok(real_ns_client, f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    for table in tables:
        _ok(real_ns_client, f"/management/v1/table/{table}/policy/set", json={"retention_days": 7})
    uuids = {table: _uuid(real_ns_client, "table", table) for table in [*tables, "lance_catalog$db$t"]}
    locations = {table: str(real_ns_client.post(f"/v1/table/{table}/describe", json={}).json()["location"]) for table in tables}
    # A table no row identifies, as a schema revision that removed the catalog's records left them (ADR 0230 §13).
    unidentified = "lance_catalog$db$unidentified"
    _ok(real_ns_client, f"/v1/table/{unidentified}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    unidentified_at = str(real_ns_client.post(f"/v1/table/{unidentified}/describe", json={}).json()["location"])
    seeding.end_trash(catalog_database.url, _uuid(real_ns_client, "table", unidentified))
    assert all(objects_held(location, StorageOptions()) for location in locations.values()), "a table holds no object, so the delete would prove nothing"
    trashed = f"table:{uuids['lance_catalog$db$t']}"
    _ok(real_ns_client, "/v1/table/lance_catalog$db$t/drop", json={})
    governed_objects = [f"namespace:{_uuid(real_ns_client, 'namespace', 'lance_catalog$db')}", *(f"table:{uuids[table]}" for table in tables)]
    assert len(governed.naming(governed_objects)) == len(governed_objects), "an object was seeded no tuple, so the revoke below would pass vacuously"
    kept = {t for t in governed.store.tuples() if t[2] == trashed}
    on_the_tables = {t for t in governed.store.tuples() if t[2] in governed_objects[1:]}
    assert kept, "the trashed table kept no grant, so the claim that it keeps them would pass vacuously"
    # The estate's own connection, as the lifespan keeps it for every door, wrapped so its second deregister fails.
    app = app_of(real_ns_client)
    failing = _SecondDeregisterFails(app.state.connections.connection(get_settings()), row_goes=row_goes)
    app.dependency_overrides[get_namespace] = lambda: failing
    control = ControlEmitterDouble()
    app.dependency_overrides[get_control_emitter] = lambda: control
    if not row_goes:
        # The attempt the failure stops: the first table is destroyed, and its grants and policy are left for the re-issue.
        stopped = real_ns_client.post("/v1/namespace/lance_catalog$db/drop", params={"purge": "true"}, json={"behavior": "Cascade"})
        assert stopped.status_code == 503, stopped.text
        # The stopped table was marked dropped before its deregister failed, and a mark is completed, never undone: the
        # failed request handed its detach to the catalog, whose next tick takes it.
        portal = real_ns_client.portal
        assert portal is not None, "the catalog's lifespan is not running"
        settled = portal.call(owed_steps.tick, Tick(app, get_settings()))
        assert (settled.settled, settled.failed) == (1, 0), settled

    finished = real_ns_client.post("/v1/namespace/lance_catalog$db/drop", params={"purge": "true"}, json={"behavior": "Cascade"})

    assert finished.status_code == 200, finished.text
    assert failing.deregisters == 4, "the failure was never injected where the case puts it, so the case would pass vacuously"
    # The table no row identifies is detached, its bytes left where a register can attach them, and announced, as the
    # estate admin's deregister leaves and announces it.
    assert real_ns_client.post(f"/v1/table/{unidentified}/describe", json={}).status_code == 404
    assert objects_held(unidentified_at, StorageOptions()), "a request deleted the bytes of a table no row names for the purge"
    assert [(event.object_id, event.object_name) for event in control.events if event.action == "table_deregistered"] == [
        (f"table:{unidentified}", unidentified)
    ]
    # No request deletes a table's bytes: each destroyed table's row stands as residue with its bytes, policy and claim,
    # which the purge ends together, and with its owner's grant, which its release revokes and tells them of: that of a
    # table the catalog detached for the stopped attempt too, which no cascade listed again and the re-issue found by
    # its namespace's edge. The namespace is gone, and every grant on it with it.
    rows = {table: seeding.read_trash(catalog_database.url, uuids[table]) for table in tables}
    assert {table for table, row in rows.items() if row is not None and row["residue"]} == set(tables)
    assert [table for table in tables if not objects_held(locations[table], StorageOptions())] == [], "a request deleted a table's bytes"
    tuples = governed.store.tuples()
    assert [t for t in tuples if t[2] == governed_objects[0]] == [], "a grant outlived the namespace it was on"
    assert {t for t in tuples if t[2] in governed_objects[1:]} == on_the_tables, "a destroyed table's grants changed before its release"
    assert [table for table in tables if seeding.read_policy(catalog_database.url, "table", uuids[table]) is None] == [], (
        "a policy went before its table's bytes"
    )
    assert {table for table, location in locations.items() if seeding.table_at(catalog_database.url, location) is None} == set(), (
        "a location was freed with a destroyed table's bytes still at it"
    )
    assert {t for t in governed.store.tuples() if t[2] == trashed} == kept, "a trashed table lost the grants its undrop needs"


def test_a_purge_of_a_table_holding_no_dataset_revokes_its_grants_at_once(governed: GovernedCatalog) -> None:
    """A declared table holds only its reservation, which the purge has nothing to take: the drop ends it there, so its
    grants go with the drop, and the answer names no transaction the purge would finish."""
    client = governed.client
    _ok(client, "/v1/namespace/lance_catalog$db/create", json={})
    _ok(client, "/v1/table/lance_catalog$db$declared/declare", json={})
    table = f"table:{_uuid(client, 'table', 'lance_catalog$db$declared')}"
    assert governed.naming([table]), "the declared table was seeded no grant, so the revoke below would pass vacuously"

    dropped = client.post("/v1/table/lance_catalog$db$declared/drop", params={"purge": "true"}, json={})

    assert dropped.status_code == 200, dropped.text
    assert dropped.json().get("transaction_id") is None, "a drop that left nothing for the purge answered a transaction"
    assert [t for t in governed.store.tuples() if t[2] == table] == [], "a grant outlived the table the drop ended"
