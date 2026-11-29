"""Writes of a warehouse or a project that race each other are decided by the catalog's database, however they
interleave (ADR 0230 §1, §6, §10).

A warehouse's id and the bucket it claims are unique columns of its row, so the database picks the winner of two creates
naming either: the second's insert waits on the first's row and meets it once it commits. A bucket backs one warehouse
(R14): two warehouses on one bucket would let a project policy set through the second govern, and reclaim the history
of, the first's tables. An id belongs to its project: another project's create under it would make that project's
admins owners of the warehouse and every table beneath it. Either rival is refused and leaves nothing behind: no row, no
tuple, and no row in the bucket's catalog. Two creates of one warehouse, its id, project and bucket, are one warehouse:
the second converges onto the first.

A warehouse names its project by a foreign key, and its create holds the project's row until it commits, while a
project's delete marks that row before it reads the warehouses naming it: whichever reaches the row first decides, so
no warehouse is left standing in a project its delete removed.

A warehouse's delete marks the row it read before its first destructive step, and ends its grants and that row in one
transaction holding it, only while the row is still marked. A create of the warehouse meanwhile is refused until the
delete has ended it, so no purge empties the bucket of a warehouse brought back while it ran; and the end of a delete
another delete finished first leaves the warehouse a create made again since, with its grants. Two deletes of one
warehouse at once do not yet run one at a time: their steps before the end are #869's (ADR 0230 §1).

A delete's mark is its compare: it lands only on the row the delete read and judged, unchanged in its protection and in
git's declaration of it, so a delete of a project or warehouse protected or declared in git after its checks changes
nothing and is told to retry. Once the mark has landed, no door's change and no tick's adoption lands on the row, so
no warehouse or project is left marked under git's declaration, where neither its delete's re-issue nor a tick could
finish it.

A create of a project that stands holds the project's row while it writes the admin's grant, so a delete of the project
starting meanwhile waits for it and then takes that grant with the rest: none is left on a project no row holds.

A create that fails takes back the grants it wrote while it still holds the new id, so a second create of that id,
waiting on the first's row, keeps the grants it writes once the first has gone: a failed create takes back no other
create's grants.

Each race is staged on the database, never with sleeps: the test holds a lock on its own connection, sends both requests
on a pool of two, waits until the server shows the catalog's sessions waiting on that lock, and then lets them go.
"""

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from secrets import token_hex
from types import ModuleType
from typing import Any, LiteralString

import httpx2
import psycopg
import pytest
from lance_namespace import ListNamespacesRequest, ServiceUnavailableError

from catalog.api.authz import hierarchy, object_grants, warehouse_grants
from catalog.api.v1.endpoints import projects as project_doors
from catalog.api.v1.endpoints import warehouses as warehouse_doors
from catalog.core.config import get_settings
from catalog.services import warehouses
from lakehouse.storage.options import StorageOptions
from tests import seeding, served_warehouses
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


#: The estate's admin, who makes both projects and so administers both.
ROOT = "root"


@pytest.fixture
def two_connections(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> PostgresDatabase:
    """The catalog's pool at two connections, for two requests held at once."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    return catalog_database


@pytest.fixture
def estate(two_connections: PostgresDatabase, governed_catalog: GovernedCatalog) -> GovernedCatalog:
    """The catalog with ``root`` its estate admin, as the catalog's declaration grants it, and the projects ``acme`` and
    ``mallory`` made through their door."""
    del two_connections
    governed_catalog.store.write((governed_catalog.person(ROOT), "admin", "estate:rask"))
    for project in ("acme", "mallory"):
        made = governed_catalog.client.post("/management/v1/projects", json={"id": project}, headers=governed_catalog.bearer(ROOT))
        assert made.status_code == 200, made.text
    return governed_catalog


def _at_once(estate: GovernedCatalog, database: PostgresDatabase, bodies: list[dict[str, Any]]) -> list[httpx2.Response]:
    """Each of ``bodies`` sent to the create door at once, held on the warehouses table until both wait on it."""
    with psycopg.connect(database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # Held on a connection of the test's own, so both creates reach the table and wait on it together.
        holder.execute("LOCK TABLE rask.warehouses IN SHARE MODE")
        started = threading.Barrier(2)

        def create(body: dict[str, Any]) -> httpx2.Response:
            started.wait()
            return estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))

        answers = [pool.submit(create, body) for body in bodies]
        until_waiting_on_a_lock(database, 2)
        holder.commit()
        return [answer.result(timeout=60) for answer in answers]


def _written_by_the_loser(tuples: set[tuple[str, str, str]], *, lost: dict[str, Any], won: dict[str, Any]) -> set[tuple[str, str, str]]:
    """The tuples only the loser of two creates could have written: every one on its own warehouse where it named an id
    of its own, and its project's edge onto the winner's warehouse where it named the winner's id."""
    if lost["id"] != won["id"]:
        return {held for held in tuples if held[2] == f"warehouse:{lost['id']}"}
    return {held for held in tuples if held == (f"project:{lost['project']}", "project", f"warehouse:{won['id']}")}


@pytest.mark.parametrize(
    ("rival_id", "rival_project", "same_bucket"),
    [
        pytest.param("rival-wh", "mallory", True, id="another-projects-warehouse-on-the-bucket"),
        pytest.param("rival-wh", "acme", True, id="a-second-warehouse-of-the-project-on-the-bucket"),
        pytest.param("acme-wh", "mallory", False, id="another-projects-warehouse-under-the-id"),
    ],
)
def test_of_two_creates_one_is_refused_and_leaves_nothing(
    estate: GovernedCatalog, two_connections: PostgresDatabase, rival_id: str, rival_project: str, same_bucket: bool
) -> None:
    bucket = f"lake-{token_hex(4)}"
    bodies = [
        {"id": "acme-wh", "project": "acme", "bucket": bucket},
        {"id": rival_id, "project": rival_project, "bucket": bucket if same_bucket else f"other-{token_hex(4)}"},
    ]

    answered = _at_once(estate, two_connections, bodies)

    assert sorted(answer.status_code for answer in answered) == [200, 409], [answer.text for answer in answered]
    won, lost = (bodies[0], bodies[1]) if answered[0].status_code == 200 else (bodies[1], bodies[0])
    refused = answered[1] if answered[0].status_code == 200 else answered[0]
    held = seeding.read_warehouse(two_connections.url, won["id"])
    assert held is not None
    lost_row = seeding.read_warehouse(two_connections.url, lost["id"]) if lost["id"] != won["id"] else None
    left = (
        refused.json()["code"],
        (held.project, held.bucket),
        lost_row,
        _written_by_the_loser(estate.store.tuples(), lost=lost, won=won),
        served_warehouses.catalog_of(get_settings(), held).list_namespaces(ListNamespacesRequest(id=[])).namespaces,
    )
    assert left == (2, (won["project"], won["bucket"]), None, set(), [won["id"]]), refused.text


@pytest.mark.parametrize(
    ("first", "answers", "holds", "stands"),
    [
        pytest.param("create", {"create": (200, None), "delete": (409, 3)}, ["acme-wh"], (True, True), id="the-create-first"),
        pytest.param("delete", {"delete": (200, None), "create": (404, 4)}, None, (False, False), id="the-delete-first"),
    ],
)
def test_a_project_delete_racing_a_warehouse_create_leaves_no_warehouse_without_its_project(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    first: str,
    answers: dict[str, tuple[int, int | None]],
    holds: list[str] | None,
    stands: tuple[bool, bool],
) -> None:
    """The request that reaches the project's row first lands and the other is refused: a create first, and the delete is
    refused naming the warehouse it now holds; a delete first, and the create is refused, its project gone."""
    bucket = f"lake-{token_hex(4)}"
    sends: dict[str, Callable[[], httpx2.Response]] = {
        "create": lambda: estate.client.post(
            "/management/v1/warehouses", json={"id": "acme-wh", "project": "acme", "bucket": bucket}, headers=estate.bearer(ROOT)
        ),
        "delete": lambda: estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)),
    }
    second = "delete" if first == "create" else "create"
    with psycopg.connect(two_connections.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # Held on the project's row, so the request sent first queues on it first and is let go first.
        holder.execute("SELECT 1 FROM rask.projects WHERE id = 'acme' FOR UPDATE")
        sent = {first: pool.submit(sends[first])}
        until_waiting_on_a_lock(two_connections, 1)
        sent[second] = pool.submit(sends[second])
        until_waiting_on_a_lock(two_connections, 2)
        holder.commit()
        answered = {name: answer.result(timeout=60) for name, answer in sent.items()}

    codes = {name: (answer.status_code, answer.json().get("code")) for name, answer in answered.items()}
    project, warehouse = seeding.read_project(two_connections.url, "acme"), seeding.read_warehouse(two_connections.url, "acme-wh")
    # What stands afterwards: the project, its delete not started, and the warehouse in it.
    left = (project is not None and project.deleting_by is None, warehouse is not None and warehouse.project == "acme")
    assert (codes, answered["delete"].json().get("holds"), left) == (answers, holds, stands), {name: answer.text for name, answer in answered.items()}


def test_the_end_of_a_delete_another_finished_leaves_the_warehouse_made_again_since(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    seeded = {held for held in estate.store.tuples() if held[2] == "warehouse:acme-wh"}
    reached, release = threading.Event(), threading.Event()
    orphaned = object_grants.orphaned_children
    calls = 0

    async def held_once(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the walk's own arguments and answer
        # The first delete waits here, past its mark and before its end, until the test has run the others.
        nonlocal calls
        calls += 1
        if calls == 1:
            reached.set()
            await asyncio.to_thread(release.wait, 30)
        return await orphaned(*args, **kwargs)

    monkeypatch.setattr(object_grants, "orphaned_children", held_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(lambda: estate.client.delete("/management/v1/warehouses/acme-wh", headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the first delete never reached its end"
        second = estate.client.delete("/management/v1/warehouses/acme-wh", headers=estate.bearer(ROOT))
        again = estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))
        release.set()
        finished = first.result(timeout=60)

    row = seeding.read_warehouse(two_connections.url, "acme-wh")
    left = (row is not None and row.deleted_at is None, {held for held in estate.store.tuples() if held[2] == "warehouse:acme-wh"})
    answers = (second.status_code, again.status_code, finished.status_code)
    assert (answers, left) == ((200, 200, 200), (True, seeded)), (second.text, again.text, finished.text)


def test_a_project_made_again_while_its_delete_starts_leaves_no_grant_on_it(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached, release = threading.Event(), threading.Event()
    seed = object_grants.seed_project_admin

    async def held_at_the_grant(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — the seed's own arguments
        # The create waits here, inside its transaction, until the test has started the delete.
        reached.set()
        await asyncio.to_thread(release.wait, 30)
        return await seed(*args, **kwargs)

    monkeypatch.setattr(object_grants, "seed_project_admin", held_at_the_grant)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(lambda: estate.client.post("/management/v1/projects", json={"id": "acme"}, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the create never reached its grant"
        deleting = pool.submit(lambda: estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)))
        until_waiting_on_a_lock(two_connections, 1, unless=deleting.done)
        release.set()
        created, deleted = creating.result(timeout=60), deleting.result(timeout=60)

    left = ({held for held in estate.store.tuples() if held[2] == "project:acme"}, seeding.read_project(two_connections.url, "acme"))
    assert ((created.status_code, deleted.status_code), left) == ((200, 200), (set(), None)), (created.text, deleted.text)


def test_a_warehouse_brought_back_while_its_purge_runs_is_refused_and_keeps_nothing(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    kept = estate.client.delete("/management/v1/warehouses/acme-wh", headers=estate.bearer(ROOT))
    assert kept.status_code == 200, kept.text
    reached, release = threading.Event(), threading.Event()
    purge = warehouses.purge_bucket

    def held_at_the_purge(bucket: str, storage_options: StorageOptions) -> int:
        # The purge waits here, before the first byte goes, until the test has sent the create.
        reached.set()
        release.wait(30)
        return purge(bucket, storage_options)

    monkeypatch.setattr(warehouses, "purge_bucket", held_at_the_purge)
    with ThreadPoolExecutor(max_workers=1) as pool:
        purging = pool.submit(lambda: estate.client.delete("/management/v1/warehouses/acme-wh", params={"purge_bucket": "true"}, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the purge never reached the bucket"
        revived = estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))
        release.set()
        purged = purging.result(timeout=60)

    left = (seeding.read_warehouse(two_connections.url, "acme-wh"), {held for held in estate.store.tuples() if held[2] == "warehouse:acme-wh"})
    answers = (purged.status_code, revived.status_code, revived.json().get("code"))
    assert (answers, left) == ((200, 409, 14), (None, set())), (purged.text, revived.text)


def _execute(url: str, statement: LiteralString) -> None:
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(statement)


def _read_warehouse(url: str) -> object:
    return seeding.read_warehouse(url, "acme-wh")


def _read_project(url: str) -> object:
    return seeding.read_project(url, "acme")


@pytest.mark.parametrize(
    ("door", "obj", "read", "change"),
    [
        pytest.param(
            "/management/v1/warehouses/acme-wh",
            "warehouse:acme-wh",
            _read_warehouse,
            "UPDATE rask.warehouses SET protected = true, protected_by = 'rival' WHERE id = 'acme-wh'",
            id="a-warehouse-protected",
        ),
        pytest.param(
            "/management/v1/warehouses/acme-wh",
            "warehouse:acme-wh",
            _read_warehouse,
            "UPDATE rask.warehouses SET managed_by = 'git' WHERE id = 'acme-wh'",
            id="a-warehouse-declared-in-git",
        ),
        pytest.param(
            "/management/v1/projects/acme",
            "project:acme",
            _read_project,
            "UPDATE rask.projects SET protected = true, protected_by = 'rival' WHERE id = 'acme'",
            id="a-project-protected",
        ),
        pytest.param(
            "/management/v1/projects/acme",
            "project:acme",
            _read_project,
            "UPDATE rask.projects SET managed_by = 'git' WHERE id = 'acme'",
            id="a-project-declared-in-git",
        ),
    ],
)
def test_a_delete_of_what_changed_after_its_checks_is_told_to_retry_and_changes_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    obj: str,
    read: Callable[[str], object],
    change: LiteralString,
) -> None:
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    if obj.startswith("warehouse:"):
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    held = {grant for grant in estate.store.tuples() if grant[2] == obj}
    changed: list[object] = []
    judge = hierarchy.require_not_protected

    def judged_then_changed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the check's own arguments
        # The delete judges the row it read; the rival's change lands then, before the delete's mark.
        judge(*args, **kwargs)
        if not changed:
            _execute(two_connections.url, change)
            changed.append(read(two_connections.url))

    monkeypatch.setattr(hierarchy, "require_not_protected", judged_then_changed)

    refused = estate.client.delete(door, headers=estate.bearer(ROOT))

    left = (read(two_connections.url), {grant for grant in estate.store.tuples() if grant[2] == obj})
    assert ((refused.status_code, refused.json().get("code")), left) == ((409, 14), (changed[0], held)), refused.text


@pytest.mark.parametrize(
    ("door", "doors", "write", "read", "mark"),
    [
        pytest.param(
            "/management/v1/warehouses/acme-wh/protection",
            warehouse_doors,
            "protect_warehouse",
            _read_warehouse,
            "UPDATE rask.warehouses SET deleting_by = 'deleter' WHERE id = 'acme-wh'",
            id="a-warehouse",
        ),
        pytest.param(
            "/management/v1/projects/acme/protection",
            project_doors,
            "protect_project",
            _read_project,
            "UPDATE rask.projects SET deleting_by = 'deleter' WHERE id = 'acme'",
            id="a-project",
        ),
    ],
)
def test_a_change_to_what_a_started_delete_ends_is_refused_and_changes_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    doors: ModuleType,
    write: str,
    read: Callable[[str], object],
    mark: LiteralString,
) -> None:
    if doors is warehouse_doors:
        body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    written = getattr(doors, write)
    marked: list[object] = []

    async def marked_then_written(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the write's own arguments
        # The door read the row before any delete of it started; a delete's mark lands then, before the door writes.
        await asyncio.to_thread(_execute, two_connections.url, mark)
        marked.append(read(two_connections.url))
        await written(*args, **kwargs)

    monkeypatch.setattr(doors, write, marked_then_written)

    refused = estate.client.post(door, json={"protected": True}, headers=estate.bearer(ROOT))

    assert ((refused.status_code, refused.json().get("code")), read(two_connections.url)) == ((409, 14), marked[0]), refused.text


#: A deferred check on the warehouses table that refuses the first insert's transaction at its commit and no other: a
#: sequence's count is kept whatever the transaction that took it does.
_REFUSED_ONCE: tuple[LiteralString, ...] = (
    "CREATE SEQUENCE rask.refusals",
    "CREATE FUNCTION rask.refused_once() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS "
    "$$ BEGIN IF nextval('rask.refusals') = 1 THEN RAISE EXCEPTION 'refused at the commit' USING ERRCODE = 'check_violation'; "
    "END IF; RETURN NULL; END $$",
    "CREATE CONSTRAINT TRIGGER refused_once AFTER INSERT ON rask.warehouses DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION rask.refused_once()",
)


def _nothing_staged(_database: PostgresDatabase) -> None:
    """The first create fails at its grant, which the case's seed raises."""


def _the_first_commit_refused(database: PostgresDatabase) -> None:
    with psycopg.connect(database.url, autocommit=True) as owner:
        for statement in _REFUSED_ONCE:
            owner.execute(statement)


@pytest.mark.parametrize(
    ("door", "body", "seeds", "seed_name", "obj", "stage", "raised", "answers"),
    [
        pytest.param(
            "/management/v1/warehouses",
            {"id": "racing-wh", "project": "acme"},
            warehouse_grants,
            "seed_warehouse",
            "warehouse:racing-wh",
            _nothing_staged,
            ServiceUnavailableError("the authorization store stopped answering"),
            (503, 200),
            id="a-warehouse-whose-grant-fails",
        ),
        pytest.param(
            "/management/v1/projects",
            {"id": "racing"},
            object_grants,
            "seed_project_admin",
            "project:racing",
            _nothing_staged,
            ServiceUnavailableError("the authorization store stopped answering"),
            (503, 200),
            id="a-project-whose-grant-fails",
        ),
        pytest.param(
            "/management/v1/warehouses",
            {"id": "racing-wh", "project": "acme"},
            warehouse_grants,
            "seed_warehouse",
            "warehouse:racing-wh",
            _the_first_commit_refused,
            None,
            (500, 200),
            id="a-warehouse-whose-commit-is-refused",
        ),
    ],
)
def test_a_failed_create_takes_back_no_grant_a_create_of_its_id_wrote_since(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    body: dict[str, str],
    seeds: Any,  # noqa: ANN401 — the module whose seed the case holds
    seed_name: str,
    obj: str,
    stage: Callable[[PostgresDatabase], None],
    raised: Exception | None,
    answers: tuple[int, int],
) -> None:
    sent = {**body, "bucket": f"lake-{token_hex(4)}"} if "project" in body else body
    stage(two_connections)
    seed, take_back = getattr(seeds, seed_name), object_grants.take_back_created
    second: dict[str, Future[httpx2.Response]] = {}
    reached = threading.Event()
    calls = 0

    async def first_waits(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the seed's own arguments and answer
        # The first create writes its grants, then waits until the second waits on its id, then fails as the case says.
        nonlocal calls
        calls += 1
        written = await seed(*args, **kwargs)
        if calls == 1:
            reached.set()
            await asyncio.to_thread(until_waiting_on_a_lock, two_connections, 1)
            if raised is not None:
                raise raised
        return written

    async def after_the_second(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the take-back's own arguments
        # Held until the second create has answered, or two seconds have passed while it cannot.
        await asyncio.to_thread(wait, [second["create"]], 2)
        await take_back(*args, **kwargs)

    monkeypatch.setattr(seeds, seed_name, first_waits)
    monkeypatch.setattr(object_grants, "take_back_created", after_the_second)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the first create never wrote its grants"
        second["create"] = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        failed, made = first.result(timeout=60), second["create"].result(timeout=60)

    held = {grant for grant in estate.store.tuples() if grant[2] == obj}
    assert ((failed.status_code, made.status_code), bool(held)) == (answers, True), (failed.text, made.text)


def test_two_creates_of_one_warehouse_at_once_both_answer_it(estate: GovernedCatalog, two_connections: PostgresDatabase) -> None:
    """A declaration re-applied twice at once, or a create retried while the first still runs, names one warehouse: the
    second create converges onto the first, and both answer the warehouse as it stands."""
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}

    first, second = _at_once(estate, two_connections, [body, body])

    answers = [(answer.status_code, answer.json()["bucket"]) for answer in (first, second)]
    # One warehouse: the two answers name the one the first create made, made once.
    assert (answers, first.json()["created_at"]) == ([(200, body["bucket"]), (200, body["bucket"])], second.json()["created_at"]), (first.text, second.text)
