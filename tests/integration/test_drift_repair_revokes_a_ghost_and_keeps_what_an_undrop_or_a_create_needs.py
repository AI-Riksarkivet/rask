"""[[LH-516]], [[LH-635]] Drift repair revokes the grants of a table or a namespace that is gone, and keeps those an undrop or
a create at work still needs.

A recoverable drop deregisters its table and keeps the table's grants (#75): its owner is the person who must undrop it,
and undrop asks `can_drop` on the table. The grants end with the trash record, at a purge or an expiry. A table in the
trash is in no catalog listing, so only its trash record tells it apart from a ghost, a table whose grants outlived it.
Measured on the live estate at helm rev 18, the reconcile ticks at 18:04 and 18:09 UTC on 2026-10-20 each planned
`table:c2-a9687292$dropped-owner (2 tuples) <- ghost_tables` in their dry-run drift repair, for a table in the trash.

A namespace's grants are judged the same way, and two more states keep them: a namespace a recoverable cascade put in the
trash keeps them for its undrop, and a create whose door wrote them and has not settled the create it filed may still
write the namespace they are for. A namespace whose drop removed it and whose revoke OpenFGA stopped part-way is a ghost:
the drop answers 503, and a retry of the drop by name is refused, since the name is gone, so only the drift repair ends
what the revoke left. What the revoke takes first is the namespace's `child` edge on its warehouse, the one tuple through
which a grant on the namespace lends sight of the warehouse (`visible_below from child` in `auth/model.fga`), so between
the interrupted drop and the repair no former grantee sees the warehouse through it.

ONE ESTATE ON MOTO, TWO SERVICES (`catalog_and_maintenance`): the real catalog app drops and creates through its doors, so
the trash rows and the filings are the ones those doors write, and maintenance runs its audit over the same control root,
on what its worker stands on, with drift repair armed, asking the catalog's own grant doors for the census and the revokes
(`catalog_doors`, [[XC-084]]). A real OpenFGA on a store of the test's own decides for the catalog and holds what its doors
write; an outage is staged at the catalog's OpenFGA client, which answers deletes until it has answered the number a step
allows and refuses every later one as a refused connection. A ghost table, a grant on a table nothing names, is the
control for tables: the audit must revoke it, so a pass that revokes nothing cannot pass. A live table and a renamed one
are no ghosts: a rename keeps the uuid its grants are held by. Every object is a uuid (``table:<uuid>``,
``namespace:<uuid>``, [[LH-524]]).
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
#: The ghost door, as maintenance's drift repair asks it.
REVOKE: Final = "/management/v1/grants/ghosts/revoke"


class _Estate:
    """Project ``acme``'s warehouse, driven by its admin through the catalog, and the maintenance service beside it."""

    def __init__(self, catalog: TestClient, maintenance: TestClient, store: StoreTuples, warehouse: str, database_url: str, dex_issuer: Any) -> None:  # noqa: ANN401, PLR0913 — the root conftest's DexIssuer
        self.database_url = database_url
        self.catalog = catalog
        self.maintenance = maintenance
        self.store = store
        self.warehouse = warehouse
        self._dex = dex_issuer

    def create_namespace(self, namespace: str) -> str:
        """``namespace`` in the warehouse; its full name."""
        name = f"{self.warehouse}${namespace}"
        answer = self.catalog.post(f"/v1/namespace/{name}/create", json={})
        assert answer.status_code == 200, answer.text
        return name

    def create_table(self, table: str) -> None:
        answer = self.catalog.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text

    def uuid_of(self, kind: str, name: str) -> str:
        """The uuid the catalog minted for the ``kind`` ``name``, which its describe answers as ``rask.uuid``."""
        answer = self.catalog.post(f"/v1/{kind}/{name}/describe", json={})
        assert answer.status_code == 200, answer.text
        return str(answer.json()["properties"][UUID_PROPERTY])

    def drop_table(self, table: str) -> None:
        answer = self.catalog.post(f"/v1/table/{table}/drop", json={})
        assert answer.status_code == 200, answer.text

    def in_trash(self, name: str) -> bool:
        return any(row["dropped_as"] == name for row in seeding.trashed(self.database_url))

    def sees_the_warehouse(self, person: str) -> bool:
        """Whether ``person`` is answered the warehouse's own describe, the read `can_get_metadata` on it opens."""
        bearer = f"Bearer {self._dex.mint(person, connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"
        answer = self.catalog.post(f"/v1/namespace/{self.warehouse}/describe", json={}, headers={"Authorization": bearer})
        assert answer.status_code in {200, 403, 404}, answer.text
        return answer.status_code == 200

    def namespace_objects(self) -> set[str]:
        return {obj for _user, _relation, obj in self.store.tuples if obj.startswith("namespace:")}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any, catalog_database: PostgresDatabase) -> Iterator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    """The catalog with a seven-day grace period, as alice, and maintenance reading the same control root with drift
    repair armed; both ask one OpenFGA store."""
    with _estate_on(moto_url, monkeypatch, openfga_store, dex_issuer, catalog_database) as standing:
        yield standing


#: A table a recoverable drop put in the trash before revision 0015, as that release's catalog wrote its row.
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
    """:func:`estate` on a database the release before revision 0015 wrote: a table it held in the trash, its row written
    there as that release's recoverable drop wrote it, and then every revision to head applied, as an upgrade does."""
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
        warehouse = f"lh516-{uuid.uuid4().hex[:10]}-wh"
        for path, body in (("/management/v1/projects", {"id": PROJECT}), ("/management/v1/warehouses", {"id": warehouse, "project": PROJECT})):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        yield _Estate(both.catalog, both.maintenance, both.store, warehouse, catalog_database.url, dex_issuer)


@contextmanager
def _deletes_until(catalog: TestClient, *, allowed: int) -> Generator[None]:
    """For the block, have the catalog's OpenFGA client answer ``allowed`` Writes that delete, and refuse every later one as
    an OpenFGA that stopped answering does; a Write that only adds is answered."""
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
    """For the block, judge each namespace a Write first grants an owner on as the ghost door would, right after the Write
    lands: what the judge answered, by object."""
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
    """A recoverable drop of the namespace ``name``, as a request to send."""
    return f"/v1/namespace/{name}/drop", {"behavior": "Cascade"}


def _undrop(name: str) -> tuple[str, dict[str, str]]:
    """The undrop of the namespace ``name``, as a request to send."""
    return f"/management/v1/namespace/{name}/undrop", {}


def _answer(catalog: TestClient, path: str, body: Mapping[str, object]) -> tuple[int, int | None]:
    """Send ``body`` to ``path``: the answer's status, and its spec code where it is a problem."""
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
    """For the block, run ``first`` and send the requests ``before`` names right before the first read of the indexes and
    those ``after`` names right after it, each through its door, while the ghost door holds its claims: their answers
    (:func:`_answer`), in order."""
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

    # The drop's revoke deletes one tuple and then meets an outage.
    with _deletes_until(estate.catalog, allowed=1):
        interrupted = estate.catalog.post(f"/v1/namespace/{ended_name}/drop", json={})
    # A create of a name another namespace holds, whose grants on the uuid it minted are not taken back in the outage: its
    # filing stands for the catalog's relay to settle.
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
    # A report read while a door moved on may name a namespace that stands; the catalog judges it again and keeps it.
    live = f"namespace:{estate.uuid_of('namespace', raw)}"
    asked = estate.catalog.post("/management/v1/grants/ghosts/revoke", json={"objects": [live]})
    assert (asked.status_code, asked.json()) == (200, {"revoked": {}, "refused": {live: f"the namespace stands as {raw!r}"}, "deferred": []})
    # Doors moving a namespace around the door's read of the indexes, which misses it: an undrop after it, of a namespace
    # the trash held, which the claim did not land on and the undrop restores; a drop before it, of a namespace that had
    # no row, which the claim holds: refused 409 (14) while the door runs, and landing once it has answered, the row its
    # claim wrote gone with it.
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
    # A create judged right after its grants land, before the index records it: its filing, written first, keeps them.
    with _judged_when_seeded(estate.catalog) as judged:
        estate.create_namespace("fresh")
    assert len(judged) == 1 and None not in judged.values(), judged

    # A claim the catalog's timer withdrew while the door read the indexes, past the lease, after which a recoverable drop
    # landed and the read missed the namespace: the row decides, so the door ends nothing of it, and the undrop works.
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

    # Another spelling of a live object's uuid (upper case) reads as no row; the door keeps it, never ending the object
    # its canonical spelling names, nor the object of another kind under the same uuid: the namespace's row, label and
    # grants, and the table's row and grants, all stand.
    assert _answer(estate.catalog, f"/management/v1/projects/{PROJECT}/labels/define", {"name": "pii", "scope": ["namespace"], "kind": "marker"}) == (200, None)
    assert _answer(estate.catalog, f"/management/v1/namespace/{raw}/labels/set", {"name": "pii"}) == (200, None)
    table_uuid = estate.uuid_of("table", f"{raw}$kept")
    standing = {obj: estate.store.naming([obj])[obj] for obj in (live, f"table:{table_uuid}")}
    rows = {key: seeding.object_row(estate.database_url, key) for key in (live.partition(":")[2], table_uuid)}
    spelled = [f"namespace:{live.partition(':')[2].upper()}", f"table:{table_uuid.upper()}"]
    # A grant written by hand on a table named by the live namespace's uuid: a ghost table, whose ending is bound to its
    # kind, so it revokes that grant and ends nothing of the namespace.
    miskinded = f"table:{live.partition(':')[2]}"
    estate.store.write((user_object(principal_key("alice")), "owner", miskinded))
    unminted = estate.catalog.post(REVOKE, json={"objects": [*spelled, miskinded]})
    assert unminted.json() == {"revoked": {miskinded: 1}, "refused": dict.fromkeys(spelled, grant_reconcile.UNMINTED), "deferred": []}, unminted.text
    assert {obj: estate.store.naming([obj])[obj] for obj in standing} == standing, "another spelling of a uuid revoked a live object's grants"
    assert {key: seeding.object_row(estate.database_url, key) for key in rows} == rows, "another spelling of a uuid ended a live object's row"
    assert (live.partition(":")[2], "pii", None) in seeding.labels(estate.database_url), "another spelling of a uuid ended a live namespace's label"

    # A claim its request left, as one that stopped after its claim committed leaves it: while it stands a drop and a
    # label's attach answer 409 (14); past the lease the catalog's timer withdraws it, deleting the row the claim wrote
    # and leaving the one that stood as it was, and the drop lands.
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
    """A destroying cascade whose revokes an outage stops: no former grantee sees the warehouse with no repair run, and
    the repair ends each ghost beneath the removed namespace (its grants, and its row, policy and labels) while it keeps a
    namespace above a table whose row stands, so no standing table is left named by nothing. The table stands in the
    trash, where a recoverable drop put it before the cascade and its grants stay until its release or the purge. Every
    object the repair ends counts against the request's limit, those beneath a namespace asked for included."""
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

    # The walk cuts the namespace's edge on the warehouse, deletes one tuple of the first namespace it ends, and meets the
    # outage.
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

    # The repair's revoke as the audit asks it, first with a limit of two objects, then whole: the namespace above the
    # table first, then the root. The limit bounds the namespaces read as well as the objects ended: the two asked for
    # first are read, and what neither reads waits, with every namespace above it.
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
    # The next audit still reports what was kept, and the catalog keeps it again.
    kept = {f"{each['kind']}:{each['id']}" for each in audit["drift_repair"]["kept_by_the_catalog"]}
    assert ({finding["fga_object"] for finding in audit["ghost_namespaces"]}, kept) == ({objects[root], objects[holding]},) * 2, audit

    # A ghost beneath a ghost asked for, whose claim the catalog's timer withdrew while the door read the indexes and
    # another request's claim then took: the root's edge on the namespace above is cut, and the ghost beneath, which the
    # door no longer holds, keeps its row and grants; both are deferred to a request that holds them.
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
    """[[XC-242]] Revision 0015 deletes every table's row, a trashed table's with the trash it held, and leaves the
    grants that trash kept for its undrop: nothing names the table, so its grants are a ghost's, and the repair, run for
    real through the catalog's ghost door, ends them. The 56 grants on tables no longer there that the dev estate's hourly
    audit counted on 2026-12-12 were such grants."""
    estate = estate_past_0015
    trashed = f"table:{_TRASHED_BEFORE_0015}"
    for person, relation in (("alice", "owner"), ("bob", "reader")):
        estate.store.write((user_object(principal_key(person)), relation, trashed))
    assert seeding.object_row(estate.database_url, str(_TRASHED_BEFORE_0015)) is None, "revision 0015 left the trashed table's row"

    with catalog_doors(estate.catalog):
        audit = audited(estate.maintenance)

    assert {target["fga_object"]: target["justified_by"] for target in audit["drift_repair"]["revoked"]} == {trashed: "ghost_tables"}, audit["drift_repair"]
    assert estate.store.naming([trashed]).get(trashed, set()) == set(), "a grant the trash kept before revision 0015 outlived the repair"
