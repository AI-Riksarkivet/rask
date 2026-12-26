"""A table, namespace or warehouse that lost its link to its container in OpenFGA is reported by the hourly audit and linked again.

Without the link the container's readers cannot read the object, though it stands and every grant on it is in place. Only
the link may be written back: a grant is a decision nobody made here. A rename or a drop that runs beside the repair must
not leave an object linked to two containers, or a link on an object that is gone.
"""

import asyncio
import uuid
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Final

import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_writes
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from maintenance.services import audit
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.governed_catalog import ROWS, GovernedCatalog, StoreTuples
from tests.integration.catalog_and_maintenance import audited, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.openfga_grants import principal_key
from tests.postgres_server import PostgresDatabase


PROJECT: Final = "acme"

type Edge = tuple[str, str, str]


def _link(obj: str, container: str) -> list[Edge]:
    """The two tuples that link `obj` to `container`: its `parent` edge, then the container's `child` edge."""
    return [(container, "parent", obj), (obj, "child", container)]


class _Estate:
    """A warehouse of the project `acme`, driven by its admin alice through the catalog, with the maintenance service."""

    def __init__(self, catalog: TestClient, maintenance: TestClient, store: StoreTuples, warehouse: str, dex_issuer: Any) -> None:  # noqa: ANN401 — the root conftest's DexIssuer
        self.catalog = catalog
        self.maintenance = maintenance
        self.store = store
        self.warehouse = warehouse
        self._dex = dex_issuer

    def namespace(self, name: str) -> tuple[str, str]:
        """Create the namespace `name` in the warehouse. Returns its full name and its OpenFGA object."""
        full = f"{self.warehouse}${name}"
        answer = self.catalog.post(f"/v1/namespace/{full}/create", json={})
        assert answer.status_code == 200, answer.text
        return full, f"namespace:{self._uuid_of('namespace', full)}"

    def table(self, name: str) -> str:
        """Create the table `name`. Returns its OpenFGA object."""
        answer = self.catalog.post(f"/v1/table/{name}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
        return f"table:{self._uuid_of('table', name)}"

    def _uuid_of(self, kind: str, name: str) -> str:
        answer = self.catalog.post(f"/v1/{kind}/{name}/describe", json={})
        assert answer.status_code == 200, answer.text
        return str(answer.json()["properties"][UUID_PROPERTY])

    def reads(self, person: str, table: str) -> bool:
        """Whether `person` may count the rows of `table`."""
        bearer = f"Bearer {self._dex.mint(person, connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"
        answer = self.catalog.post(f"/v1/table/{table}/count_rows", json={}, headers={"Authorization": bearer})
        assert answer.status_code in {200, 403, 404}, answer.text
        return answer.status_code == 200

    def links(self, obj: str) -> set[Edge]:
        """The link tuples that name `obj` as the object of a container."""
        return {edge for edge in self.store.tuples if edge[1:] == ("parent", obj) or edge[:2] == (obj, "child")}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any, catalog_database: PostgresDatabase) -> Iterator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    """The catalog and maintenance with its repair on. The catalog's pool of two lets a request run beside the repair."""
    assert catalog_database.url
    env = {
        "RASK_DATABASE_POOL_SIZE": "2",
        "MAINTENANCE_DRIFT_REPAIR_ENABLED": "true",
        "MAINTENANCE_DRIFT_REPAIR_DRY_RUN": "false",
        "MAINTENANCE_TUPLE_REBUILD_ENABLED": "true",
        "MAINTENANCE_TUPLE_REBUILD_DRY_RUN": "false",
        "MAINTENANCE_CATALOG_URL": CATALOG_URL,
    }
    with catalog_and_maintenance(moto_url, monkeypatch, env=env, openfga_store=openfga_store, dex_issuer=dex_issuer) as both:
        warehouse = f"unlinked-{uuid.uuid4().hex[:10]}-wh"
        for path, body in (("/management/v1/projects", {"id": PROJECT}), ("/management/v1/warehouses", {"id": warehouse, "project": PROJECT})):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        yield _Estate(both.catalog, both.maintenance, both.store, warehouse, dex_issuer)


def test_an_audit_names_what_lost_its_link_and_the_containers_reader_reads_again(estate: _Estate) -> None:
    raw, raw_object = estate.namespace("raw")
    _, other_object = estate.namespace("other")
    lost, bare, strayed, doubled = (estate.table(f"{raw}${name}") for name in ("lost", "bare", "strayed", "doubled"))
    warehouse_object = f"warehouse:{estate.warehouse}"
    estate.store.write((user_object(principal_key("bob")), "reader", warehouse_object))
    assert estate.reads("bob", f"{raw}$lost"), "bob never read the table through the warehouse, so losing it would prove nothing"
    whole = estate.store.tuples

    broken = [*_link(raw_object, warehouse_object), *_link(lost, raw_object), *_link(bare, raw_object)]
    # With its link and its owner gone, the table holds no tuple at all. The owner is a grant, which the repair must not write.
    owner_of_bare = next(edge for edge in whole if edge[1:] == ("owner", bare))
    # No door leaves a table inheriting from a namespace its name is not in. Writing the link its name says would give it two.
    astray = _link(strayed, raw_object)[0]
    estate.store.delete(*broken, owner_of_bare, astray)
    elsewhere = {_link(strayed, other_object)[0], _link(doubled, other_object)[0]}
    estate.store.write(*elsewhere)
    assert not [edge for edge in estate.store.tuples if bare in edge]
    assert not any(estate.reads("bob", f"{raw}${name}") for name in ("lost", "bare"))
    with catalog_doors(estate.catalog):
        found = audited(estate.maintenance)

    assert {(each["fga_object"], each["container"], tuple(each["missing"]), tuple(each["linked_elsewhere"])) for each in found["unlinked_objects"]} == {
        (raw_object, warehouse_object, ("parent", "child"), ()),
        (lost, raw_object, ("parent", "child"), ()),
        (strayed, raw_object, ("parent",), (other_object,)),
        (doubled, raw_object, (), (other_object,)),
    }
    assert [each["table"] for each in found["ungoverned_tables"]] == [f"{raw}$bare"]
    repaired = found["drift_repair"]
    assert {each["fga_object"]: each["written"] for each in repaired["linked"]} == {
        obj: [" ".join(edge) for edge in _link(obj, container)] for obj, container in ((raw_object, warehouse_object), (lost, raw_object), (bare, raw_object))
    }
    assert repaired["kept_by_the_catalog"] == [], "an object linked elsewhere was asked for, though the catalog always refuses it"
    assert all(estate.reads("bob", f"{raw}${name}") for name in ("lost", "bare"))
    repaired_store = (whole - {astray, owner_of_bare}) | elsewhere
    assert estate.store.tuples == repaired_store, "the repair wrote more than the links that were lost"

    asked = estate.catalog.post("/management/v1/grants/links/rebuild", json={"objects": [strayed, doubled]})
    assert asked.status_code == 200, asked.text
    assert {obj: other_object in reason for obj, reason in asked.json()["refused"].items()} == {strayed: True, doubled: True}
    assert estate.store.tuples == repaired_store


@pytest.mark.parametrize("lost", ["project", "child"])
def test_an_audit_names_the_half_a_warehouses_link_lost_and_writes_it_back(estate: _Estate, lost: str) -> None:
    """The project has lost its admins too. The link it still holds gives nobody a right, so it is reported all the same."""
    warehouse, project = f"warehouse:{estate.warehouse}", f"project:{PROJECT}"
    link = {"project": (project, "project", warehouse), "child": (warehouse, "child", project)}
    admins = [edge for edge in estate.store.tuples if edge[1:] == ("admin", project)]
    whole = estate.store.tuples - set(admins)
    assert admins and set(link.values()) <= whole
    estate.store.delete(link[lost], *admins)

    with catalog_doors(estate.catalog):
        found = audited(estate.maintenance)

    assert found["untenanted_warehouses"] == [{"id": estate.warehouse, "project": PROJECT, "missing": [lost]}]
    assert found["unreferenced_projects"] == [{"id": PROJECT}]
    assert {(each["user"], each["relation"], each["object"]) for each in found["tuple_rebuild"]["written"]} == set(link.values())
    assert estate.store.tuples == whole


class _Beside:
    """One request that is sent beside the repair, and its answer."""

    def __init__(self, estate: _Estate, database: PostgresDatabase, path: str, body: dict[str, object]) -> None:
        self._estate, self._database, self._path, self._body = estate, database, path, body
        self._threads = ThreadPoolExecutor(max_workers=1)
        self.status: Future[int] | None = None

    def send(self) -> Future[int]:
        """Send the request from a thread of its own."""
        self.status = self._threads.submit(lambda: self._estate.catalog.post(self._path, json=self._body).status_code)
        return self.status

    def until_it_waits_or_is_answered(self) -> None:
        until_waiting_on_a_lock(self._database, 1, unless=self.send().done)


@pytest.mark.parametrize("lands", ["between-the-report-and-the-repair", "as-the-repair-writes"])
@pytest.mark.parametrize("moves", ["a-rename-into-another-namespace", "a-drop-of-the-namespace"])
def test_a_rename_or_a_drop_beside_the_repair_leaves_one_right_link_or_none(
    estate: _Estate, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, moves: str, lands: str
) -> None:
    raw, raw_object = estate.namespace("raw")
    other, other_object = estate.namespace("other")
    if moves == "a-drop-of-the-namespace":
        obj, container, linked_after = raw_object, f"warehouse:{estate.warehouse}", set[Edge]()
        beside = _Beside(estate, catalog_database, f"/v1/namespace/{raw}/drop?purge=true", {})
    else:
        obj, container = estate.table(f"{raw}$moving"), raw_object
        linked_after = set(_link(obj, other_object))
        beside = _Beside(estate, catalog_database, f"/v1/table/{raw}$moving/rename", {"new_namespace_id": other.split("$"), "new_table_name": "moving"})
    # Only the container's edge: a rename refuses a table whose own edge is not on the namespace it leaves.
    estate.store.delete(_link(obj, container)[1])

    if lands == "as-the-repair-writes":
        write = fga_writes.write_tuples

        async def writing(client: Any, tuples: list[fga_writes.ClientTuple], **kwargs: Any) -> None:  # noqa: ANN401 — the seam's own arguments
            if kwargs["origin"] == "link_repair":
                await asyncio.to_thread(beside.until_it_waits_or_is_answered)
            await write(client, tuples, **kwargs)

        monkeypatch.setattr(fga_writes, "write_tuples", writing)
    else:
        repair = audit.repair_drift

        async def repairing(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the seam's own arguments
            beside.send().result(timeout=30)
            return await repair(*args, **kwargs)

        monkeypatch.setattr(audit, "repair_drift", repairing)
    with catalog_doors(estate.catalog):
        found = audited(estate.maintenance)

    assert [each["fga_object"] for each in found["unlinked_objects"]] == [obj]
    assert beside.status is not None and beside.status.result(timeout=30) == 200
    assert estate.links(obj) == linked_after, found["drift_repair"]
    repaired = found["drift_repair"]
    written = [each["fga_object"] for each in repaired["linked"]]
    kept = [f"{each['kind']}:{each['id']}" for each in repaired["kept_by_the_catalog"]]
    assert (written, kept) == (([obj], []) if lands == "as-the-repair-writes" else ([], [obj])), repaired
