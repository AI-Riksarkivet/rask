"""Maintenance's audit revokes the grants of a table or namespace that is gone, and keeps those somebody still needs.

A recoverable drop keeps the grants, so that the owner can undrop. The table is then in no listing, and only its trash
record tells it from a ghost, an object whose grants outlived it. A create writes its grants before the object exists.
"""

import uuid
from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Final

import psycopg
import pytest
from fastapi.testclient import TestClient
from openfga_sdk.client.models import ClientWriteRequest

from catalog.api import owed_steps
from catalog.api.ticks import Tick
from catalog.core.config import get_settings
from catalog.services import grant_reconcile, namespace_judgements
from catalog.services.request_lease import LEASE
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import namespace_index
from tests import seeding
from tests.app_state import app_of
from tests.governed_catalog import ROWS, GovernedCatalog, StoreTuples
from tests.integration.catalog_and_maintenance import audited, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.openfga_grants import principal_key
from tests.postgres_server import PostgresDatabase, PostgresServer


PROJECT = "acme"
#: The door maintenance asks to revoke the grants of ghosts.
REVOKE: Final = "/management/v1/grants/ghosts/revoke"


class _Estate:
    """A warehouse of the project `acme`, driven by its admin through the catalog, with the maintenance service."""

    def __init__(self, catalog: TestClient, maintenance: TestClient, store: StoreTuples, warehouse: str, database_url: str, dex_issuer: Any) -> None:  # noqa: ANN401, PLR0913 — the root conftest's DexIssuer
        self.database_url = database_url
        self.catalog = catalog
        self.maintenance = maintenance
        self.store = store
        self.warehouse = warehouse
        self._dex = dex_issuer

    def create_namespace(self, namespace: str) -> str:
        """Create `namespace` in the warehouse. Returns its full name."""
        name = f"{self.warehouse}${namespace}"
        answer = self.catalog.post(f"/v1/namespace/{name}/create", json={})
        assert answer.status_code == 200, answer.text
        return name

    def create_table(self, table: str) -> None:
        answer = self.catalog.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text

    def uuid_of(self, kind: str, name: str) -> str:
        """The uuid the catalog gave the table or namespace `name`."""
        answer = self.catalog.post(f"/v1/{kind}/{name}/describe", json={})
        assert answer.status_code == 200, answer.text
        return str(answer.json()["properties"][UUID_PROPERTY])

    def drop_table(self, table: str) -> None:
        answer = self.catalog.post(f"/v1/table/{table}/drop", json={})
        assert answer.status_code == 200, answer.text

    def in_trash(self, name: str) -> bool:
        return any(row["dropped_as"] == name for row in seeding.trashed(self.database_url))

    def sees_the_warehouse(self, person: str) -> bool:
        """Whether `person` may describe the warehouse."""
        bearer = f"Bearer {self._dex.mint(person, connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"
        answer = self.catalog.post(f"/v1/namespace/{self.warehouse}/describe", json={}, headers={"Authorization": bearer})
        assert answer.status_code in {200, 403, 404}, answer.text
        return answer.status_code == 200

    def namespace_objects(self) -> set[str]:
        return {obj for _user, _relation, obj in self.store.tuples if obj.startswith("namespace:")}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any, catalog_database: PostgresDatabase) -> Iterator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    """The catalog, called as alice, which keeps a dropped object for seven days, and maintenance with its repair on."""
    with _estate_on(moto_url, monkeypatch, openfga_store, dex_issuer, catalog_database) as standing:
        yield standing


#: A table that was in the trash before schema revision 0015.
_TRASHED_BEFORE_0015: Final = uuid.UUID("5d0c2f8e-6b1f-4f7e-9a51-0c3a1c1e2f15")


@pytest.fixture
def estate_past_0015(
    moto_url: str,
    monkeypatch: pytest.MonkeyPatch,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
) -> Iterator[_Estate]:
    """`estate` on a database that held a table in the trash at revision 0014 and was then upgraded to the newest."""
    postgres.database_at(catalog_database, "0014")
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute(
            "INSERT INTO rask.governed_objects (object_uuid, kind, dropped_at, deadline, dropped_by, dropped_as, location) "
            "VALUES (%s, 'table', now(), now() + interval '7 days', 'user:alice', 'acme-old$raw$dropped', 's3://acme-old/raw/dropped.lance')",
            (_TRASHED_BEFORE_0015,),
        )
    postgres.migrate_to(catalog_database, "head")
    with _estate_on(moto_url, monkeypatch, openfga_store, dex_issuer, catalog_database) as standing:
        yield standing


@contextmanager
def _estate_on(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any, catalog_database: PostgresDatabase) -> Generator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    env = {
        "LANCE_TRASH_GRACE_DAYS": "7",
        "MAINTENANCE_DRIFT_REPAIR_ENABLED": "true",
        "MAINTENANCE_DRIFT_REPAIR_DRY_RUN": "false",
        "MAINTENANCE_CATALOG_URL": CATALOG_URL,
    }
    with catalog_and_maintenance(moto_url, monkeypatch, env=env, openfga_store=openfga_store, dex_issuer=dex_issuer) as both:
        warehouse = f"drifted-{uuid.uuid4().hex[:10]}-wh"
        for path, body in (("/management/v1/projects", {"id": PROJECT}), ("/management/v1/warehouses", {"id": warehouse, "project": PROJECT})):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        yield _Estate(both.catalog, both.maintenance, both.store, warehouse, catalog_database.url, dex_issuer)


@contextmanager
def _deletes_until(catalog: TestClient, *, allowed: int) -> Generator[None]:
    """An OpenFGA outage that lets the first `allowed` deletes through. Writes that only add still succeed."""
    client = app_of(catalog).state.fga
    write: Callable[..., Awaitable[Any]] = client.write
    answered = 0

    async def failing(body: ClientWriteRequest, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's own options and answer
        nonlocal answered
        if body.deletes:
            if answered >= allowed:
                raise ConnectionRefusedError("OpenFGA is not answering")
            answered += 1
        return await write(body, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(client, "write", failing)
        yield


@contextmanager
def _judged_when_seeded(catalog: TestClient) -> Generator[dict[str, str | None]]:
    """Judge each new namespace as the ghost door would, right after its owner is granted.

    Yields the reason it was kept, by object, or `None` where it would have been revoked.
    """
    state = app_of(catalog).state
    client = state.fga
    write: Callable[..., Awaitable[Any]] = client.write
    judged: dict[str, str | None] = {}

    async def judging(body: ClientWriteRequest, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's own options and answer
        answer = await write(body, *args, **kwargs)
        for each in body.writes or []:
            if each.relation == "owner" and each.object.startswith("namespace:") and each.object not in judged:
                async with grant_reconcile.judging(state.database, state.settings, [each.object]) as judgement:
                    judged.update(judgement.refusals)
        return answer

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(client, "write", judging)
        yield judged


def _drop(name: str) -> tuple[str, dict[str, str]]:
    """The path and body of a recoverable drop of the namespace `name`."""
    return f"/v1/namespace/{name}/drop", {"behavior": "Cascade"}


def _undrop(name: str) -> tuple[str, dict[str, str]]:
    """The path and body of an undrop of the namespace `name`."""
    return f"/management/v1/namespace/{name}/undrop", {}


def _answer(catalog: TestClient, path: str, body: Mapping[str, object]) -> tuple[int, int | None]:
    """Post `body` to `path`. Returns the status, and the spec's code when it is an error."""
    answer = catalog.post(path, json=body)
    return answer.status_code, answer.json().get("code") if answer.status_code >= 400 else None


@contextmanager
def _around_the_index_read(
    catalog: TestClient,
    *,
    first: Callable[[], None] = lambda: None,
    before: Sequence[tuple[str, dict[str, str]]] = (),
    after: Sequence[tuple[str, dict[str, str]]] = (),
) -> Generator[list[tuple[int, int | None]]]:
    """Act while the ghost door is at work and holds its claims, around its first read of the namespace indexes.

    `first` runs and the requests in `before` are sent just before the read, those in `after` just after it. Yields their
    answers in order.
    """
    real = namespace_index.recorded_namespaces
    answered: list[tuple[int, int | None]] = []
    pending = [True]

    def moving(*args: Any, **kwargs: Any) -> namespace_index.RecordedNamespaces:  # noqa: ANN401 — the reader's own arguments
        if not pending:
            return real(*args, **kwargs)
        pending.clear()
        first()
        answered.extend(_answer(catalog, path, body) for path, body in before)
        read = real(*args, **kwargs)
        answered.extend(_answer(catalog, path, body) for path, body in after)
        return read

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(namespace_index, "recorded_namespaces", moving)
        yield answered


def test_an_audit_revokes_a_ghost_and_keeps_what_an_undrop_or_a_create_needs(estate: _Estate) -> None:
    raw = estate.create_namespace("raw")
    for table in (f"{raw}$kept", f"{raw}$dropped", f"{raw}$before"):
        estate.create_table(table)
    renamed = estate.catalog.post(f"/v1/table/{raw}$before/rename", json={"new_table_name": "after"})
    assert renamed.status_code == 200, renamed.text
    dropped = f"table:{estate.uuid_of('table', f'{raw}$dropped')}"
    estate.drop_table(f"{raw}$dropped")
    gone = str(uuid.uuid4())
    estate.store.write((user_object(principal_key("alice")), "owner", f"table:{gone}"))
    trashed_name = estate.create_namespace("trashed")
    trashed = f"namespace:{estate.uuid_of('namespace', trashed_name)}"
    assert estate.catalog.post(f"/v1/namespace/{trashed_name}/drop", json={"behavior": "Cascade"}).status_code == 200
    ended_name = estate.create_namespace("ended")
    ended = f"namespace:{estate.uuid_of('namespace', ended_name)}"
    estate.store.write((user_object(principal_key("bob")), "reader", ended))
    assert estate.sees_the_warehouse("bob"), "bob's grant on the namespace lends no sight of the warehouse, so losing it would pass vacuously"

    # The one tuple deleted before the outage is the namespace's edge on its warehouse, through which bob saw it.
    with _deletes_until(estate.catalog, allowed=1):
        interrupted = estate.catalog.post(f"/v1/namespace/{ended_name}/drop", json={})
    # A create of a name that is taken. The outage keeps it from taking its grants back, so the catalog still holds the
    # create as unfinished.
    before = estate.namespace_objects()
    with _deletes_until(estate.catalog, allowed=0):
        collided = estate.catalog.post(f"/v1/namespace/{raw}/create", json={})
    creating = estate.namespace_objects() - before
    assert (interrupted.status_code, collided.status_code, len(creating)) == (503, 409, 1), (interrupted.text, collided.text, creating)
    assert (user_object(principal_key("bob")), "reader", ended) in estate.store.tuples, "the outage took bob's grant, so the test proves nothing"
    assert not estate.sees_the_warehouse("bob"), "a grant on a namespace a drop removed still lends sight of its warehouse"
    held = estate.store.naming([dropped, trashed, *creating])
    assert len(held) == 2 + len(creating) and estate.in_trash(f"{raw}$dropped") and estate.in_trash(trashed_name), (
        "nothing an undrop or a create needs was kept"
    )

    with catalog_doors(estate.catalog):
        audit = audited(estate.maintenance)

    assert audit["ghost_tables"] == [{"kind": "table", "id": gone, "fga_object": f"table:{gone}", "tuples": 1}]
    assert {finding["fga_object"] for finding in audit["ghost_namespaces"]} == {ended, *creating}
    revoked = {target["fga_object"]: target["justified_by"] for target in audit["drift_repair"]["revoked"]}
    assert revoked == {f"table:{gone}": "ghost_tables", ended: "ghost_namespaces"}, audit["drift_repair"]
    assert {f"{kept['kind']}:{kept['id']}" for kept in audit["drift_repair"]["kept_by_the_catalog"]} == creating
    assert estate.store.naming([dropped, trashed, *creating, ended, f"table:{gone}"]) == held, (
        "the audit revoked a grant an undrop or a create needs, or kept a ghost's"
    )
    # An outdated report may name a namespace that stands. The catalog judges it again and keeps it.
    live = f"namespace:{estate.uuid_of('namespace', raw)}"
    asked = estate.catalog.post("/management/v1/grants/ghosts/revoke", json={"objects": [live]})
    assert (asked.status_code, asked.json()) == (200, {"revoked": {}, "refused": {live: f"the namespace stands as {raw!r}"}, "deferred": []})
    # Somebody moves a namespace while the ghost door reads the indexes, which then miss it. An undrop succeeds, as the
    # door takes no claim on what the trash holds. A drop of a namespace the door has claimed is refused until the door has
    # answered. The claim wrote a row for it, which must be gone by then.
    dropping = estate.create_namespace("dropping")
    moving = f"namespace:{estate.uuid_of('namespace', dropping)}"
    assert seeding.object_row(estate.database_url, moving.partition(":")[2]) is None, "the namespace had a row already"
    for case, (before, after), answers, why in (
        (trashed, ([], [_undrop(trashed_name)]), [(200, None)], "a trash record keeps the namespace for its undrop"),
        (moving, ([_drop(dropping)], []), [(409, 14)], f"the namespace stands as {dropping!r}"),
    ):
        grants = estate.store.naming([case])[case]
        with _around_the_index_read(estate.catalog, before=before, after=after) as answered:
            raced = estate.catalog.post("/management/v1/grants/ghosts/revoke", json={"objects": [case, live]})
        assert (answered, raced.status_code, raced.json()["revoked"], raced.json()["refused"].get(case)) == (answers, 200, {}, why), (case, raced.text)
        assert grants <= estate.store.naming([case]).get(case, set()), f"{case} lost its grants to the repair while a door moved it"
    assert seeding.object_row(estate.database_url, moving.partition(":")[2]) is None, "the claim's withdrawal left the row it wrote"
    assert _answer(estate.catalog, *_drop(dropping)) == (200, None) and estate.in_trash(dropping), "a drop refused by a claim did not land once it went"
    # A create judged after its grants are written and before the index lists it. The catalog recorded the create first,
    # and that record keeps the grants.
    with _judged_when_seeded(estate.catalog) as judged:
        estate.create_namespace("fresh")
    assert len(judged) == 1 and None not in judged.values(), judged

    # The door's claim expired while it read the indexes, the catalog's timer withdrew it, and a recoverable drop landed.
    # The door must see from the row that it holds the namespace no more, or the undrop would find no grants.
    restorable = estate.create_namespace("restorable")
    restored = f"namespace:{estate.uuid_of('namespace', restorable)}"
    grants = estate.store.naming([restored])[restored]
    portal = estate.catalog.portal
    assert portal is not None
    ticking = portal

    def lapsed_and_dropped() -> None:
        seeding.age_table_step(estate.database_url, restored.partition(":")[2], by=LEASE + timedelta(minutes=1))
        ticking.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))

    with _around_the_index_read(estate.catalog, first=lapsed_and_dropped, before=[_drop(restorable)]) as answered:
        raced = estate.catalog.post(REVOKE, json={"objects": [restored]})
    assert (answered, raced.json()) == ([(200, None)], {"revoked": {}, "refused": {}, "deferred": [restored]}), raced.text
    assert estate.store.naming([restored])[restored] == grants, "the door ended a namespace its lapsed claim no longer held"
    assert _answer(estate.catalog, *_undrop(restorable)) == (200, None)

    # A live object's uuid in upper case finds no row. The door must not take that for a ghost and end the live object.
    assert _answer(estate.catalog, f"/management/v1/projects/{PROJECT}/labels/define", {"name": "pii", "scope": ["namespace"], "kind": "marker"}) == (200, None)
    assert _answer(estate.catalog, f"/management/v1/namespace/{raw}/labels/set", {"name": "pii"}) == (200, None)
    table_uuid = estate.uuid_of("table", f"{raw}$kept")
    standing = {obj: estate.store.naming([obj])[obj] for obj in (live, f"table:{table_uuid}")}
    rows = {key: seeding.object_row(estate.database_url, key) for key in (live.partition(":")[2], table_uuid)}
    spelled = [f"namespace:{live.partition(':')[2].upper()}", f"table:{table_uuid.upper()}"]
    # A grant written by hand on a table with the live namespace's uuid. That table is a ghost, and only its grant may go.
    miskinded = f"table:{live.partition(':')[2]}"
    estate.store.write((user_object(principal_key("alice")), "owner", miskinded))
    unminted = estate.catalog.post(REVOKE, json={"objects": [*spelled, miskinded]})
    assert unminted.json() == {"revoked": {miskinded: 1}, "refused": dict.fromkeys(spelled, grant_reconcile.UNMINTED), "deferred": []}, unminted.text
    assert {obj: estate.store.naming([obj])[obj] for obj in standing} == standing, "another spelling of a uuid revoked a live object's grants"
    assert {key: seeding.object_row(estate.database_url, key) for key in rows} == rows, "another spelling of a uuid ended a live object's row"
    assert (live.partition(":")[2], "pii", None) in seeding.labels(estate.database_url), "another spelling of a uuid ended a live namespace's label"

    # A request stopped and left its claims. They refuse a drop and a label until they expire. The catalog's timer then
    # withdraws them, deletes the row a claim wrote and leaves the row that was there before as it was.
    rowless, protected = estate.create_namespace("rowless"), estate.create_namespace("protected")
    keys = {name: estate.uuid_of("namespace", name) for name in (rowless, protected)}
    assert _answer(estate.catalog, f"/management/v1/namespace/{protected}/protection", {"protected": True}) == (200, None)
    stood = seeding.object_row(estate.database_url, keys[protected])
    state = app_of(estate.catalog).state

    async def stopped_after_its_claim() -> None:
        async with state.database.writing() as session:
            await namespace_judgements.claim(session, list(keys.values()), by="a request that stopped")

    portal.call(stopped_after_its_claim)
    assert _answer(estate.catalog, *_drop(rowless)) == (409, 14)
    assert _answer(estate.catalog, f"/management/v1/namespace/{protected}/labels/set", {"name": "pii"}) == (409, 14)
    for key in keys.values():
        seeding.age_table_step(estate.database_url, key, by=LEASE + timedelta(minutes=1))
    portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))
    assert (seeding.object_row(estate.database_url, keys[rowless]), seeding.object_row(estate.database_url, keys[protected])) == (None, stood)
    assert _answer(estate.catalog, *_drop(rowless)) == (200, None)


def test_a_cascade_an_outage_stops_lends_no_sight_and_the_audit_ends_its_ghosts_below_what_stands(estate: _Estate) -> None:
    """An outage stops a drop of a whole namespace tree part-way. Nobody may see the warehouse through it afterwards.

    The repair ends the ghosts it left with their rows, policies and labels, but keeps a namespace above a table that
    still has a row, here one in the trash.
    """
    root = estate.create_namespace("cascade")
    granted, holding, kept = (estate.create_namespace(f"cascade${name}") for name in ("a", "b", "c"))
    estate.create_table(f"{holding}$t")
    objects = {name: f"namespace:{estate.uuid_of('namespace', name)}" for name in (root, granted, holding, kept)}
    kept_uuid = objects[kept].partition(":")[2]
    for path, body in (
        (f"/management/v1/namespace/{kept}/policy/set", {"retention_days": 7}),
        (f"/management/v1/projects/{PROJECT}/labels/define", {"name": "pii", "scope": ["namespace"], "kind": "marker"}),
        (f"/management/v1/namespace/{kept}/labels/set", {"name": "pii"}),
    ):
        answer = estate.catalog.post(path, json=body)
        assert answer.status_code == 200, f"{path}: {answer.text}"
    table = f"table:{estate.uuid_of('table', f'{holding}$t')}"
    estate.drop_table(f"{holding}$t")
    bob = user_object(principal_key("bob"))
    for relation in ("reader", "describer"):
        estate.store.write((bob, relation, objects[granted]))
    assert estate.sees_the_warehouse("bob"), "bob's grants beneath the namespace lend no sight of the warehouse, so losing it would pass vacuously"

    # The two deletes before the outage are the namespace's edge on the warehouse and one tuple of the first child.
    with _deletes_until(estate.catalog, allowed=2):
        stopped = estate.catalog.post(f"/v1/namespace/{root}/drop", params={"purge": "true"}, json={"behavior": "Cascade"})
    assert stopped.status_code == 503, stopped.text
    assert {t for t in estate.store.tuples if t[0] == bob}, "the outage took every grant bob held, so the test proves nothing"
    assert not estate.sees_the_warehouse("bob"), "a grant beneath a namespace a stopped cascade removed lends sight of its warehouse"
    on_the_table = estate.store.naming([table])[table]
    assert estate.in_trash(f"{holding}$t"), "the dropped table holds no row, so nothing below the namespace stands"

    def held_for_kept() -> tuple[bool, bool, bool]:
        row = seeding.object_row(estate.database_url, kept_uuid) is not None
        policy = seeding.read_policy(estate.database_url, "namespace", kept_uuid) is not None
        return row, policy, any(str(each[0]) == kept_uuid for each in seeding.labels(estate.database_url))

    assert held_for_kept() == (True, True, True), "the cascade ended what the catalog keeps for a namespace it never reached"

    # First with a limit of two objects, then without. The limit counts the namespaces read as well as those ended, so what
    # was not read waits, and so does every namespace above it.
    revoke = "/management/v1/grants/ghosts/revoke"
    ghosts = [objects[granted], objects[kept]]
    capped = estate.catalog.post(revoke, json={"objects": [objects[root], *ghosts], "limit": 2})
    with catalog_doors(estate.catalog):
        asked = estate.catalog.post(revoke, json={"objects": [objects[holding], objects[root]]})
        audit = audited(estate.maintenance)

    assert capped.status_code == 200, capped.text
    first = set(capped.json()["revoked"])
    assert (first, capped.json()["refused"], capped.json()["deferred"]) == (
        {objects[granted]},
        {},
        sorted({objects[root], objects[holding], objects[kept]}),
    ), capped.json()
    assert asked.status_code == 200, asked.text
    assert (set(asked.json()["revoked"]), set(asked.json()["refused"])) == (set(ghosts) - first, {objects[root], objects[holding]}), asked.json()
    assert all(table in reason for reason in asked.json()["refused"].values()), asked.json()
    assert not {t for t in estate.store.tuples if t[0] == bob}, "a ghost's grant outlived the repair"
    assert held_for_kept() == (False, False, False), "the repair left what the catalog kept for a ghost namespace"
    assert estate.store.naming([table])[table] == on_the_table, "the repair changed the grants of a table whose row stands"
    # The next audit reports what was kept, and the catalog keeps it again.
    kept = {f"{each['kind']}:{each['id']}" for each in audit["drift_repair"]["kept_by_the_catalog"]}
    assert ({finding["fga_object"] for finding in audit["ghost_namespaces"]}, kept) == ({objects[root], objects[holding]},) * 2, audit

    # A ghost below another. While the door read the indexes, its claim on the lower one expired and another request took
    # it. The door may cut the upper one's edge, but must leave the lower one's row and grants to that request.
    above = estate.create_namespace("above")
    ghost_root = estate.create_namespace("above$r")
    ghost_child = estate.create_namespace("above$r$c")
    assert _answer(estate.catalog, f"/management/v1/namespace/{ghost_child}/labels/set", {"name": "pii"}) == (200, None)
    nested = {name: f"namespace:{estate.uuid_of('namespace', name)}" for name in (ghost_root, ghost_child)}
    with _deletes_until(estate.catalog, allowed=0):
        assert estate.catalog.post(f"/v1/namespace/{ghost_root}/drop", params={"purge": "true"}, json={"behavior": "Cascade"}).status_code == 503
    child_uuid = nested[ghost_child].partition(":")[2]
    edge = (nested[ghost_root], "child", f"namespace:{estate.uuid_of('namespace', above)}")
    on_the_child = estate.store.naming([nested[ghost_child]])[nested[ghost_child]]
    assert edge in estate.store.tuples, "the stopped cascade cut the root's edge, so the door's cut proves nothing"
    portal = estate.catalog.portal
    assert portal is not None
    ticking = portal
    state = app_of(estate.catalog).state

    async def taken_by_another() -> None:
        async with state.database.writing() as session:
            await namespace_judgements.claim(session, [child_uuid], by="another request")

    def lapsed_and_taken() -> None:
        seeding.age_table_step(estate.database_url, child_uuid, by=LEASE + timedelta(minutes=1))
        ticking.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))
        ticking.call(taken_by_another)

    with _around_the_index_read(estate.catalog, first=lapsed_and_taken):
        raced = estate.catalog.post(REVOKE, json={"objects": [nested[ghost_root]]})
    assert (raced.status_code, raced.json()) == (200, {"revoked": {}, "refused": {}, "deferred": sorted(nested.values())}), raced.text
    assert edge not in estate.store.tuples, "the root's edge on the namespace above stands"
    assert estate.store.naming([nested[ghost_child]])[nested[ghost_child]] == on_the_child, "the door ended grants of a ghost it no longer held"
    assert seeding.object_row(estate.database_url, child_uuid) is not None, "the door deleted the row of a ghost another request's claim holds"


def test_the_grants_a_trash_kept_before_revision_0015_are_revoked_by_the_repair(estate_past_0015: _Estate) -> None:
    """Schema revision 0015 deletes the rows of the tables in the trash, but not their grants, which then belong to nothing."""
    estate = estate_past_0015
    trashed = f"table:{_TRASHED_BEFORE_0015}"
    for person, relation in (("alice", "owner"), ("bob", "reader")):
        estate.store.write((user_object(principal_key(person)), relation, trashed))
    assert seeding.object_row(estate.database_url, str(_TRASHED_BEFORE_0015)) is None, "revision 0015 left the trashed table's row"

    with catalog_doors(estate.catalog):
        audit = audited(estate.maintenance)

    assert {target["fga_object"]: target["justified_by"] for target in audit["drift_repair"]["revoked"]} == {trashed: "ghost_tables"}, audit["drift_repair"]
    assert estate.store.naming([trashed]).get(trashed, set()) == set(), "a grant the trash kept before revision 0015 outlived the repair"
