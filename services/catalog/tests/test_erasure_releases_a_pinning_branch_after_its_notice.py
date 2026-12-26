"""A settled erasure tells the requester and the table's owners, then releases what pins its residual at the deadline.

A tag whose version reads clean, its subject rows hidden by a deletion vector, still keeps the subject's bytes. Lance
refuses to delete a branch another is cut from, so a release deletes a subtree from its leaves and recreates it from its
root.
"""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import boto3
import lance
import lance_namespace
import psycopg
import pytest
from announcement_filings import age_filings
from erasure_rig import PREDICATE, SUBJECT, erasure_doors, rows
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from openfga_sdk import OpenFgaClient
from openfga_sdk.models import FgaObject, ListUsersResponse, User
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
from lakehouse.governed.fga_resilience import expect_list_deadline
from lakehouse.governed.signing_key import SIGNING_STATE
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.callers import person
from tests.catalog_settings import catalog_settings, governed_settings
from tests.control_emitter_double import ControlEmitterDouble
from tests.door_tables import judged
from tests.exported_points import Exported
from tests.postgres_server import PostgresDatabase


_TABLE_ID = ["db", "subjects"]
_NOTICE = "erasure_release_scheduled"


def _created(root: Path, catalog_pool: Database) -> LanceNamespace:
    """The table `subjects` at v1, holding alice and bob."""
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
    """The uuid a release names the table by."""
    return table_claims.resolve(ns, database, _TABLE_ID).require_uuid()


def _tagged_over_a_plain_delete(root: Path, catalog_pool: Database) -> LanceNamespace:
    """A plain delete hides alice at v2, which the tag `trained` names. v3 adds carol."""
    ns = _created(root, catalog_pool=catalog_pool)
    open_by_name(ns, StorageOptions(), _TABLE_ID).delete(PREDICATE)
    open_by_name(ns, StorageOptions(), _TABLE_ID).tags.create("trained", 2)
    open_by_name(ns, StorageOptions(), _TABLE_ID).insert(rows("carol"))
    return ns


def _pinned_subtree(root: Path, catalog_pool: Database) -> LanceNamespace:
    """`work` is cut from main v2 and gains eve at v3. `deeper` is cut from that v3 and tagged `t1`."""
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
def _catalog(  # noqa: PLR0913 (the app's collaborators)
    ns: LanceNamespace, tmp_path: Path, *, grace_days: int, emitter: ControlEmitterDouble, clock: _Clock, catalog_pool: Database, **store: str
) -> Generator[tuple[TestClient, Release]]:
    """The erasure doors on one app, and the release's tick on it. `store` is an S3 endpoint, for a table on S3."""
    settings = catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control"), LANCE_ERASURE_RELEASE_GRACE_DAYS=grace_days, **store)
    application = erasure_doors(ns, settings)

    table = f"table:{_table_uuid(ns, catalog_pool)}"

    async def _owners(obj: str) -> list[str]:
        # The owners are the uuid's, which grants are held by. Any other object has none.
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
    """Record the release of `_pinned_subtree`'s pins as a verification leaves it, and answer the table's uuid."""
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
    """The tick is stopped here once its tag is gone and before it announces the deletion.

    It filed the deletion first, so the relay of events owed announces it, once, and a later tick ends the release.
    """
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
        # This app has no bus and no signer, so its relay only records what is owed.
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
    """The `extra` of each event of `action` the catalog owes the bus."""
    with psycopg.connect(database.url, autocommit=True) as superuser:
        rows = superuser.execute("SELECT body FROM rask.events_owed WHERE state = 'owed'").fetchall()
    events = [json.loads(body) if isinstance(body, str) else body for (body,) in rows]
    return [event["extra"] for event in events if event.get("action") == action]


def _dies_once(monkeypatch: pytest.MonkeyPatch, owner: type, name: str, *, after: int) -> None:
    """Make `owner.name` raise once, on the call after `after` successful ones."""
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
    """Main moves on meanwhile, and each branch must still come back where the release recorded it.

    When the tick dies between its deletes, `late` is cut from `work` before the next one. Lance would refuse to delete
    `work` while `late` stands, so `late` goes and comes back with the subtree.
    """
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
        assert (handed_back.get("claimed_by"), handed_back.get("last_error")) == (None, "OSError"), handed_back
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
    """Another replica's tick may have added `late` to the plan, deleted it and died since this one read the release.

    Planning from the earlier read would leave `late` deleted for good.
    """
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
    """Lance's reclaim reads the refs once, so a branch recreated meanwhile could be cut from a version it deletes."""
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
    """A deregister ends the table's row and keeps the bytes, so the release has no row to hold and runs without a hold."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    table_uuid = _scheduled(ns, catalog_database, catalog_pool, "1" * 32, due_at=clock.now)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        seeding.end_trash(catalog_database.url, table_uuid)
        tick = run_release()

    assert (tick.changed > 0, seeding.erasure_release(catalog_database.url, "1" * 32)) == (True, None), tick
    assert "t1" not in open_by_name(ns, StorageOptions(), _TABLE_ID).tags.list()


def test_a_failing_release_holds_back_no_other_and_one_with_no_bytes_left_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database, catalog_database: PostgresDatabase, moto_url: str
) -> None:
    """A tick takes one release here, and the earliest due fails every time: bytes at its location open as no table.

    That location is on S3 at the key `growth%`, since a key is read literally and a location is not. The next has no
    object left, so nothing pins the subject, and the last is released.
    """
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock, exported = ControlEmitterDouble(), _Clock(), Exported()
    bucket = f"unopenable-{uuid4().hex[:8]}"
    store = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="k", aws_secret_access_key="s", region_name="us-east-1")
    store.create_bucket(Bucket=bucket)
    store.put_object(Bucket=bucket, Key="growth%/stray", Body=b"left")
    for release_id, location, late in (("a" * 32, f"s3://{bucket}/growth%25", 2), ("b" * 32, tmp_path / "data" / "gone", 1)):
        seeding.put_erasure_release(
            catalog_database.url, release_id, table_uuid=str(uuid4()), location=str(location), refs=["tag:t1"], due_at=clock.now - timedelta(hours=late)
        )
    _scheduled(ns, catalog_database, catalog_pool, "c" * 32, due_at=clock.now)
    monkeypatch.setattr(erasure_release, "due", partial(erasure_release.due, limit=1))
    monkeypatch.setattr(release_tick, "_attempts", exported.meter.create_counter("attempts"), raising=False)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool, s3_endpoint=moto_url) as (_client, run_release):
        for _ in range(4):
            run_release()

    left = {release_id: seeding.erasure_release(catalog_database.url, release_id * 32) is not None for release_id in "abc"}
    assert left == {"a": True, "b": False, "c": False}, "a failing release held back one due after it"
    assert exported.points("attempts") == [({"lance.catalog.outcome": outcome}, count) for outcome, count in (("failed", 2), ("gone", 1), ("released", 1))]


def test_a_release_the_database_refuses_leaves_the_obligation_open_and_nobody_told(
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """Otherwise people would be told of a release nothing will perform."""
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
    """The ticks of two replicas can overlap. The lease is judged on the database's clock."""
    ns = _pinned_subtree(tmp_path / "data", catalog_pool=catalog_pool)
    emitter, clock = ControlEmitterDouble(), _Clock()
    _scheduled(ns, catalog_database, catalog_pool, "2" * 32, due_at=clock.now, claimed_by="another-tick")
    seeding.age_erasure_release_claim(catalog_database.url, "2" * 32, by=held_for)

    with _catalog(ns, tmp_path, grace_days=0, emitter=emitter, clock=clock, catalog_pool=catalog_pool) as (_client, run_release):
        tick = run_release()

    left = seeding.erasure_release(catalog_database.url, "2" * 32)
    holder = "released" if left is None else left["claimed_by"]
    # The five changes: `t1`, `deeper` and `work` deleted, then `work` and `deeper` recreated.
    assert (tick.changed, holder) == ((5, "released") if taken_over else (0, "another-tick")), (tick, left)


#: What another system's error text may carry: an address, a credential.
_INTERNALS = "fga.internal:8081 refused token s3cr3t"

_OWNERS_UNREAD = "the table's owners could not be read, so only the requester is told"


async def _owners_unread(obj: str) -> list[str]:
    raise RuntimeError(f"{_INTERNALS} reading {obj}")


def _unopened(*_args: object) -> None:
    raise OSError(_INTERNALS)


def _plant_owners_unread(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[door.get_table_owners] = lambda: _owners_unread


class _CutAtTheDeadline:
    """An OpenFGA client whose ListUsers stops at the server's deadline with one of the owners found."""

    async def list_users(self, _body: object, options: object = None) -> ListUsersResponse:
        return ListUsersResponse(users=[User(object=FgaObject(type="user", id="dex~olivia"))])


def _plant_owners_cut(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    assert isinstance(client.app, FastAPI)
    openfga = cast(OpenFgaClient, _CutAtTheDeadline())
    expect_list_deadline(openfga, 1e-6)
    client.app.dependency_overrides[door.get_table_owners] = lambda: door.get_table_owners(openfga, governed_settings())


def _plant_table_unopened(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    del client
    monkeypatch.setattr(door, "_open_cold", _unopened)


@pytest.mark.parametrize(
    ("plant", "surface", "detail", "state"),
    [
        pytest.param(_plant_owners_unread, "notice", _OWNERS_UNREAD, "released", id="the-owners-unread"),
        pytest.param(_plant_owners_cut, "notice", _OWNERS_UNREAD, "released", id="the-owners-cut-at-openfgas-deadline"),
        pytest.param(
            _plant_table_unopened,
            "verify",
            "the verification could not open the table on a fresh session; nothing was verified",
            "open",
            id="the-table-unopened",
        ),
    ],
)
def test_a_failed_surface_is_answered_and_stored_in_the_catalogs_words(
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    monkeypatch: pytest.MonkeyPatch,
    plant: Callable[[TestClient, pytest.MonkeyPatch], None],
    surface: str,
    detail: str,
    state: str,
    catalog_pool: Database,
) -> None:
    """Every maintainer of the table can read the obligation, so it says what failed and never what the failure said."""
    ns = _tagged_over_a_plain_delete(tmp_path / "data", catalog_pool=catalog_pool)
    with _catalog(ns, tmp_path, grace_days=7, emitter=ControlEmitterDouble(), clock=_Clock(), catalog_pool=catalog_pool) as (client, _run_release):
        plant(client, monkeypatch)
        obligation = _record(client)
        erasure_job(open_by_name(ns, StorageOptions(), _TABLE_ID).uri, PREDICATE).run()
        verified = _verify(client, obligation)
        listed = client.get("/management/v1/erasures").json()

    answered = [s["detail"] for s in verified["report"]["surfaces"] if s["surface"] == surface]
    assert (answered, _INTERNALS in str(listed)) == ([detail], False), (verified["report"]["surfaces"], listed)
    assert verified["obligation"]["state"] == state
