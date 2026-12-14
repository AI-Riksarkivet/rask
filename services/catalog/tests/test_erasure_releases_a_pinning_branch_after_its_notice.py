"""A settled erasure tells each person, then releases what pins its residual at the deadline ([[LH-178]], ADR 0138).

A verification settles an obligation only once every head is clean ([[LH-493]], ADR 0163), so what can still pin
a residual is a tag over a version whose subject rows a deletion vector hides: the version reads clean, so the tag
is kept as a reproducibility pointer, and it keeps the subject's bytes. The notice goes to the obligation's
requester and the table's owners, and the release tick deletes the tag at the deadline.

A release may name branches too, and the tick's contract for them stands: Lance refuses to delete a branch
another branch is cut from, so it takes the subtree leaf-first and recreates it top-down, ``work`` from main's head
and ``deeper`` from ``work`` (ADR 0138, ``a1b_child_branch_release.py`` on branch
``prototype/lance-erasure-and-commit-door``), and a tick cut short is finished at the reference it recorded.

Driven through the erasure doors on one app, with the release's tick run on that app's event loop as its timer runs it,
against real pylance on ``tmp_path``: the claim is the whole path a person sees, from the notice to an erasure that
completes.
"""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

import lance
import lance_namespace
import psycopg
import pytest
from announcement_filings import age_filings
from erasure_rig import PREDICATE, SUBJECT, erasure_doors, rows
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from tables_by_name import open_by_name

from catalog.api import erasure_release as release_tick
from catalog.api import events_relay
from catalog.api.announcing import Filing
from catalog.api.dependencies import get_clock, get_control_emitter
from catalog.api.events_relay import attach_filings_resume
from catalog.api.security import authenticate
from catalog.api.ticks import Tick
from catalog.api.v1.endpoints import erasure as door
from catalog.core.identifiers import with_minted_uuid
from catalog.services import erasure_release, table_claims
from catalog.services.request_lease import LEASE
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.governed.signing_key import SIGNING_STATE
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.callers import person
from tests.catalog_settings import catalog_settings
from tests.control_emitter_double import ControlEmitterDouble
from tests.door_tables import judged
from tests.postgres_server import PostgresDatabase


_TABLE_ID = ["db", "subjects"]
_NOTICE = "erasure_release_scheduled"


def _created(root: Path, catalog_pool: Database) -> LanceNamespace:
    """``subjects`` at v1, alice and bob, through the catalog's create path, its claim on the control root beside ``root``."""
    ns = lance_namespace.connect("dir", {"root": str(root)})
    ns.create_namespace(CreateNamespaceRequest(id=_TABLE_ID[:-1], properties=with_minted_uuid(None)))
    registry = ControlRoot(control_root=str(root.parent / "control"), storage_options={})
    create_table(
        ns,
        StorageOptions(),
        _TABLE_ID,
        table=rows(SUBJECT, "bob"),
        root=str(root),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder="db$subjects",
    )
    return ns


def _table_uuid(ns: LanceNamespace, database: Database) -> str:
    """The uuid the table's row records, which a release names it by (ADR 0173 §8)."""
    return table_claims.resolve(ns, database, _TABLE_ID).require_uuid()


def _tagged_over_a_plain_delete(root: Path, catalog_pool: Database) -> LanceNamespace:
    """A writer's plain delete hides alice at v2, which a run's tag ``trained`` names; v3 adds carol."""
    ns = _created(root, catalog_pool=catalog_pool)
    open_by_name(ns, StorageOptions(), _TABLE_ID).delete(PREDICATE)
    open_by_name(ns, StorageOptions(), _TABLE_ID).tags.create("trained", 2)
    open_by_name(ns, StorageOptions(), _TABLE_ID).insert(rows("carol"))
    return ns


def _pinned_subtree(root: Path, catalog_pool: Database) -> LanceNamespace:
    """main v2 adds carol; ``work`` cut from main v2 gains eve at v3; ``deeper`` cut from (work, 3), tagged ``t1``."""
    ns = _created(root, catalog_pool=catalog_pool)
    open_by_name(ns, StorageOptions(), _TABLE_ID).insert(rows("carol"))
    lance.write_dataset(rows("eve"), open_by_name(ns, StorageOptions(), _TABLE_ID).create_branch("work", 2), mode="append")
    open_by_name(ns, StorageOptions(), _TABLE_ID).create_branch("deeper", ("work", 3))
    open_by_name(ns, StorageOptions(), _TABLE_ID).tags.create("t1", ("deeper", 3))
    return ns


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


type Release = Callable[[], release_tick.ErasureReleaseTick]


@contextmanager
def _catalog(
    ns: LanceNamespace, tmp_path: Path, *, grace_days: int, emitter: ControlEmitterDouble, clock: _Clock, catalog_pool: Database
) -> Generator[tuple[TestClient, Release]]:
    """The erasure doors on one app, and the release's tick over that app, judged by ``clock`` and announced on ``emitter``."""
    settings = catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control"), LANCE_ERASURE_RELEASE_GRACE_DAYS=grace_days)
    application = erasure_doors(ns, settings)

    table = f"table:{_table_uuid(ns, catalog_pool)}"

    async def _owners(obj: str) -> list[str]:
        # The owners of the table's uuid, which its grants are held by (ADR 0173 §8); any other object has none.
        return ["user:dex~olivia", "user:dex~alice%40corp"] if obj == table else []

    application.dependency_overrides[authenticate] = lambda: person("alice@corp", sub="alice")
    application.dependency_overrides[get_control_emitter] = lambda: emitter
    application.dependency_overrides[door.get_table_owners] = lambda: _owners
    application.dependency_overrides[get_clock] = lambda: clock
    with TestClient(application, raise_server_exceptions=False) as client:

        def release() -> release_tick.ErasureReleaseTick:
            assert client.portal is not None, "the release ticks inside the app's lifespan"
            return client.portal.call(release_tick.tick, Tick(application, settings, clock=clock, control=cast(Any, emitter)))

        yield client, release


def _branches(ns: LanceNamespace) -> dict[str, tuple[str | None, int]]:
    return {name: (meta["parent_branch"], meta["parent_version"]) for name, meta in open_by_name(ns, StorageOptions(), _TABLE_ID).branches.list().items()}


def _record(client: TestClient) -> str:
    response = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": PREDICATE, "retain_days": 0})
    assert response.status_code == 202, response.text
    return str(response.json()["obligation_id"])


def _verify(client: TestClient, obligation_id: str) -> dict[str, Any]:
    response = client.post(f"/management/v1/table/db$subjects/erasure/{obligation_id}/verify", json={"predicate": PREDICATE})
    assert response.status_code == 200, response.text
    return response.json()


def _scheduled(
    ns: LanceNamespace, database: PostgresDatabase, catalog_pool: Database, release_id: str, *, due_at: datetime, claimed_by: str | None = None
) -> str:
    """The release ``release_id`` of ``_pinned_subtree``'s pins, due at ``due_at``, as a verification leaves it; the
    table's uuid."""
    table_uuid = _table_uuid(ns, catalog_pool)
    location = open_by_name(ns, StorageOptions(), _TABLE_ID).uri
    refs = ["tag:t1", "branch:deeper", "branch:work"]
    seeding.put_erasure_release(database.url, release_id, table_uuid=table_uuid, location=location, refs=refs, due_at=due_at, claimed_by=claimed_by)
    return table_uuid


def test_a_settled_erasure_tells_each_person_then_releases_its_pin_at_the_deadline(  # noqa: PLR0913 — the fixtures
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tick at the deadline files each ref it changes before the ref moves (ADR 0205): stopped once its tag is gone,
    before it sends, it leaves the deletion for the relay of events owed, which judges it from the table's refs once its
    lease has passed and owes it, once; a later tick ends the release, announcing nothing again."""
    ns = _tagged_over_a_plain_delete(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()

    with _catalog(ns, tmp_path, grace_days=7, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (client, run_release):
        obligation = _record(client)
        erasure_job(open_by_name(ns, StorageOptions(), _TABLE_ID).uri, PREDICATE).run()
        verified = _verify(client, obligation)
        refs = ["tag:trained"]
        assert ([pin["ref"] for pin in verified["report"]["pinned_by"]], verified["obligation"]["state"]) == (refs, "released")
        release = verified["report"]["release"]
        due = datetime.fromisoformat(release["due_at"])
        assert (release["refs"], release["notified"], due) == (refs, ["user:dex~alice%40corp", "user:dex~olivia"], clock.now + timedelta(days=7))
        notices = [event for event in emitter.events if event.action == _NOTICE]
        table = f"table:{_table_uuid(ns, catalog_pool)}"
        assert [(e.object_id, e.object_name, e.actor, e.extra["subject"], e.extra["refs"], datetime.fromisoformat(e.extra["due_at"])) for e in notices] == [
            (table, "db$subjects", "user:dex~alice%40corp", subject, refs, due) for subject in ("user:dex~alice%40corp", "user:dex~olivia")
        ]

        clock.now = due - timedelta(seconds=1)
        run_release()
        assert "trained" in open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list(), "nothing is released before the deadline"

        clock.now = due + timedelta(seconds=1)
        with monkeypatch.context() as during:
            during.setattr(Filing, "send", _stopped)
            run_release()
        sent_by_the_tick = [event.action for event in emitter.events if event.action == "table_tag_deleted"]
        age_filings(catalog_database.url)
        # The relay on this app judges and owes; with no bus and no signer wired it publishes nothing.
        application = cast(FastAPI, client.app)
        attach_filings_resume(application)
        application.state.bus = None
        setattr(application.state, SIGNING_STATE, None)
        assert client.portal is not None
        relayed = client.portal.call(events_relay.tick, Tick(application, catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control"))))
        run_release()
        again = _verify(client, _record(client))

    assert (again["report"]["complete"], again["report"]["residual_versions"], again["report"]["release"]) == (True, [], None), again["report"]["surfaces"]
    assert "trained" not in open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list()
    assert (
        sent_by_the_tick,
        (relayed.judged, relayed.unlanded),
        _owed(catalog_database, "table_tag_deleted"),
        seeding.erasure_release(catalog_database.url, obligation),
    ) == (
        [],
        (1, 0),
        [{"tag": "trained", "release_id": obligation}],
        None,
    )


class _StoppedError(Exception):
    """The tick's process ending once its change landed, before it sends."""


def _stopped(*_args: object, **_kwargs: object) -> None:
    raise _StoppedError


def _owed(database: PostgresDatabase, action: str) -> list[dict[str, Any]]:
    """The ``extra`` of each event of ``action`` the catalog owes the bus."""
    with psycopg.connect(database.url, autocommit=True) as superuser:
        rows = superuser.execute("SELECT body FROM rask.events_owed WHERE state = 'owed'").fetchall()
    events = [json.loads(body) if isinstance(body, str) else body for (body,) in rows]
    return [event["extra"] for event in events if event.get("action") == action]


def _dies_once(monkeypatch: pytest.MonkeyPatch, owner: type, name: str, *, after: int) -> None:
    """Make ``owner.name`` raise once, on the call after ``after`` successful ones, as a store going away mid-release would."""
    real, calls = getattr(owner, name), iter(range(after + 1))

    def _flaky(self: object, *args: Any, **kwargs: Any) -> Any:
        if next(calls, None) == after:
            raise OSError("the store went away mid-release")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, name, _flaky)


@pytest.mark.parametrize("dies_in", ["recreate", "deletes"])
def test_a_release_cut_short_is_finished_at_the_reference_it_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dies_in: str, catalog_pool: Database, catalog_database: PostgresDatabase
) -> None:
    """The release records where each branch comes back before it deletes one, so a tick that dies is finished
    by the next at that reference, not at wherever main moved to. Dying between its deletes, ``late`` is cut
    from ``work`` before the next tick: Lance would refuse ``work``'s delete while it stands, so it goes with
    the subtree and comes back from ``work``."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    _scheduled(ns, catalog_database, catalog_pool, "0" * 32, due_at=clock.now)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        recorded = open_by_name(ns, StorageOptions(), _TABLE_ID).version
        if dies_in == "recreate":
            _dies_once(monkeypatch, lance.LanceDataset, "create_branch", after=0)
        else:
            _dies_once(monkeypatch, type(open_by_name(ns, StorageOptions(), _TABLE_ID).branches), "delete", after=1)
        run_release()
        handed_back = seeding.erasure_release(catalog_database.url, "0" * 32) or {}
        assert (handed_back.get("claimed_by"), handed_back.get("last_error")) == (None, "the store went away mid-release"), handed_back
        expected = {"work": (None, recorded), "deeper": ("work", recorded)}
        if dies_in == "deletes":
            assert set(_branches(ns)) == {"work"}, "the first tick deleted the leaf and died before its parent"
            open_by_name(ns, StorageOptions(), _TABLE_ID).create_branch("late", ("work", None))
            expected["late"] = ("work", recorded)
        else:
            assert _branches(ns) == {}, "the first tick deleted the subtree and died before recreating it"
        open_by_name(ns, StorageOptions(), _TABLE_ID).insert(rows("zed"))
        run_release()

    assert _branches(ns) == expected


def test_a_tick_on_an_earlier_read_releases_what_a_tick_since_added_to_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database, catalog_database: PostgresDatabase
) -> None:
    """Two replicas' ticks can read one due release, and the second to act may come after the first extended its plan
    with a branch cut from the subtree, deleted it and handed the release back: it plans from the release as that tick
    left it, so the branch comes back with the subtree rather than staying deleted."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    _scheduled(ns, catalog_database, catalog_pool, "3" * 32, due_at=clock.now)
    branches = type(open_by_name(ns, StorageOptions(), _TABLE_ID).branches)
    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        recorded = open_by_name(ns, StorageOptions(), _TABLE_ID).version
        _dies_once(monkeypatch, branches, "delete", after=1)
        run_release()
        earlier = catalog_pool.read_blocking(partial(erasure_release.due, now=clock.now))
        open_by_name(ns, StorageOptions(), _TABLE_ID).create_branch("late", ("work", None))
        _dies_once(monkeypatch, branches, "delete", after=1)
        run_release()
        assert set(_branches(ns)) == {"work"}, "the second tick deleted late and died before work"

        async def _read_before(session: object, *, now: datetime, limit: int = erasure_release.BATCH) -> list[erasure_release.ReleaseRecord]:
            del session, now, limit
            return earlier

        monkeypatch.setattr(erasure_release, "due", _read_before)
        run_release()

    assert _branches(ns) == {"work": (None, recorded), "deeper": ("work", recorded), "late": ("work", recorded)}


def test_a_release_waits_while_a_reclaim_holds_the_tables_history(tmp_path: Path, catalog_pool: Database, catalog_database: PostgresDatabase) -> None:
    """A release recreates branches at the versions it recorded, and Lance's reclaim reads the refs once, so a branch
    recreated while a reclaim runs could be cut from a version it deletes ([[LH-308]]). The tick changes no ref and
    leaves the release for a later one."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    table_uuid = _scheduled(ns, catalog_database, catalog_pool, "1" * 32, due_at=clock.now)
    branches, tags = _branches(ns), open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list()
    seeding.put_history_hold(catalog_database.url, table_uuid, work="reclaim")

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        tick = run_release()

    assert tick.changed == 0, tick
    assert (_branches(ns), open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list()) == (branches, tags), (
        "the release changed refs while a reclaim held the history"
    )
    waiting = seeding.erasure_release(catalog_database.url, "1" * 32)
    assert waiting is not None and waiting["claimed_by"] is None, f"the release did not wait unclaimed for a later tick: {waiting}"


def test_a_release_whose_table_was_deregistered_releases_its_pins_and_ends(tmp_path: Path, catalog_pool: Database, catalog_database: PostgresDatabase) -> None:
    """A deregister keeps the bytes the release acts on and ends the table's row, so no table holds the location and nobody
    can take its history: the release runs without a hold and ends, as an erasure cannot be blocked (ADR 0138)."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    table_uuid = _scheduled(ns, catalog_database, catalog_pool, "1" * 32, due_at=clock.now)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        seeding.end_trash(catalog_database.url, table_uuid)
        tick = run_release()

    assert (tick.changed > 0, seeding.erasure_release(catalog_database.url, "1" * 32)) == (True, None), tick
    assert "t1" not in open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list()


def test_a_release_the_database_refuses_leaves_the_obligation_open_and_nobody_told(
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """The obligation is released, its release recorded and each person's notice owed in one transaction: a release the
    database does not take releases nothing and tells nobody, so no one is told of a release nothing will perform."""
    ns = _tagged_over_a_plain_delete(tmp_path / "data", catalog_pool=catalog_pool)
    emitter = ControlEmitterDouble()
    with _catalog(ns, tmp_path, grace_days=7, emitter=emitter, clock=_Clock(), catalog_pool=catalog_pool) as (client, _run_release):
        obligation = _record(client)
        erasure_job(open_by_name(ns, StorageOptions(), _TABLE_ID).uri, PREDICATE).run()
        with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
            superuser.execute("REVOKE INSERT ON rask.erasure_releases FROM rask_catalog")

        refused = client.post(f"/management/v1/table/db$subjects/erasure/{obligation}/verify", json={"predicate": PREDICATE})

    kept = seeding.erasure_obligation(catalog_database.url, obligation)
    assert refused.status_code == 500, refused.text
    assert (kept is not None and kept["state"], seeding.erasure_release(catalog_database.url, obligation)) == ("open", None), kept
    assert [event.action for event in emitter.events if event.action == _NOTICE] == []


@pytest.mark.parametrize(
    ("held_for", "taken_over"),
    [
        pytest.param(LEASE - timedelta(minutes=1), False, id="a-claim-inside-its-lease-is-left-to-its-tick"),
        pytest.param(LEASE + timedelta(minutes=1), True, id="a-claim-past-its-lease-is-taken-over"),
    ],
)
def test_a_release_another_tick_holds_is_taken_over_only_once_its_lease_has_passed(
    tmp_path: Path, held_for: timedelta, taken_over: bool, catalog_pool: Database, catalog_database: PostgresDatabase
) -> None:
    """Two replicas' ticks can overlap, so a tick acts only on a release no tick holds, or one whose tick's claim is older
    than a request's lease on the database's clock: a tick that died holding it is replaced, a live one is not."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    _scheduled(ns, catalog_database, catalog_pool, "2" * 32, due_at=clock.now, claimed_by="another-tick")
    seeding.age_erasure_release_claim(catalog_database.url, "2" * 32, by=held_for)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        tick = run_release()

    left = seeding.erasure_release(catalog_database.url, "2" * 32)
    holder = "released" if left is None else left["claimed_by"]
    # Taken over: t1 deleted, deeper and work deleted leaf-first and recreated top-down.
    assert (tick.changed, holder) == ((5, "released") if taken_over else (0, "another-tick")), (tick, left)


#: What a failure the catalog does not choose the words of may carry: an address, a credential.
_INTERNALS = "fga.internal:8081 refused token s3cr3t"


async def _owners_unread(obj: str) -> list[str]:
    raise RuntimeError(f"{_INTERNALS} reading {obj}")


def _unopened(*_args: object) -> None:
    raise OSError(_INTERNALS)


def _plant_owners_unread(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[door.get_table_owners] = lambda: _owners_unread


def _plant_table_unopened(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    del client
    monkeypatch.setattr(door, "_open_cold", _unopened)


_PLANTED = {"notice": _plant_owners_unread, "verify": _plant_table_unopened}


@pytest.mark.parametrize(
    ("surface", "detail"),
    [
        pytest.param("notice", "the table's owners could not be read, so only the requester is told", id="the-owners-unread"),
        pytest.param("verify", "the verification could not open the table on a fresh session; nothing was verified", id="the-table-unopened"),
    ],
)
def test_a_failed_surface_is_answered_and_stored_in_the_catalogs_words(
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
    detail: str,
    catalog_pool: Database,
) -> None:
    """A failure's own text goes to the log: the verification's answer and the obligation the listing serves to every
    maintainer of the table say what failed, never what the failure said."""
    ns = _tagged_over_a_plain_delete(tmp_path / "data", catalog_pool=catalog_pool)
    with _catalog(ns, tmp_path, grace_days=7, emitter=ControlEmitterDouble(), clock=_Clock(), catalog_pool=catalog_pool) as (client, _run_release):
        _PLANTED[surface](client, monkeypatch)
        obligation = _record(client)
        erasure_job(open_by_name(ns, StorageOptions(), _TABLE_ID).uri, PREDICATE).run()
        verified = _verify(client, obligation)
        listed = client.get("/management/v1/erasures").json()

    answered = [s["detail"] for s in verified["report"]["surfaces"] if s["surface"] == surface]
    assert (answered, _INTERNALS in str(listed)) == ([detail], False), (verified["report"]["surfaces"], listed)
