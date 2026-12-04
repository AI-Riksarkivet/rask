"""A deleted branch is kept whole for the grace period, and comes back with every commit made on it ([[LH-429]]).

Lance's own branch delete removes `tree/<branch>/`, and recreating the branch where it was cut restores none of its
commits (measured on pylance 14.0.3). Where a warehouse keeps what is dropped for a while, the catalog hides the branch
instead and holds the version it was cut from with a tag, so the parent's cleanup deletes nothing the branch reads.
What it keeps of each is a row of `rask.hidden_branches` under its table's row ([[LH-619]]). Driven through the catalog's
own doors on a real `dir` root and the catalog's own database; the branch's name holds a `/`, which its reference file
spells `%2F`.
"""

import json
import shutil
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import anyio.to_thread
import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.concurrency import run_in_threadpool
from lance._dataset.refs import Tags

from catalog.services.hidden_branch_rows import HiddenBranch
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests.integration.live_catalog import catalog_bus, catalog_tick, live_catalog
from tests.postgres_server import PostgresDatabase


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_TABLE = "lance_catalog$db$t"
_BRANCH = "team/work"
_DELETE = f"/v1/table/{_TABLE}/branches/delete"
_RESTORE = f"/management/v1/table/{_TABLE}/branches/restore"
_ERASURE = f"/management/v1/table/{_TABLE}/erasure"


def _rows(*ids: int) -> bytes:
    table = pa.table({"id": pa.array(ids, pa.int64())})
    return encode_arrow_stream(table)


@contextmanager
def _a_table_with_a_branch_holding_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, grace_days: str = "1", announcing: bool = False
) -> Generator[httpx.Client]:
    """A catalog keeping drops for ``grace_days``, table ``t`` holding ids 1 and 2, and its branch ``team/work``, cut
    there, holding 10 as well; ``announcing``, on a bus, owing each control event it announces."""
    env = {"LANCE_TRASH_GRACE_DAYS": grace_days}
    if announcing:
        catalog_bus(monkeypatch)
        env["LANCE_CONTROL_EMIT_ENABLED"] = "true"
    with live_catalog(tmp_path / "catalog", monkeypatch, **env) as url, httpx.Client(base_url=url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/create", content=_rows(1, 2), headers=_ARROW).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/branches/create", json={"name": _BRANCH}).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/insert", params={"branch": _BRANCH}, content=_rows(10), headers=_ARROW).status_code == 200
        yield catalog


def _root(catalog: httpx.Client) -> Path:
    return Path(catalog.post(f"/v1/table/{_TABLE}/describe", json={"vend_credentials": False}).json()["location"].removeprefix("file://"))


def _branch_ids(catalog: httpx.Client) -> list[int]:
    return sorted(lance.dataset(str(_root(catalog))).checkout_version((_BRANCH, None)).to_table()["id"].to_pylist())


def _later() -> datetime:
    return datetime.now(UTC) + timedelta(days=2)


def test_a_deleted_branch_is_restored_with_the_commits_made_on_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200

        restored = catalog.post(_RESTORE, json={"name": _BRANCH})

        assert (restored.status_code, restored.json(), _branch_ids(catalog)) == (200, {"restored": [_BRANCH]}, [1, 2, 10])


def _create(name: str) -> Callable[[httpx.Client], httpx.Response]:
    return lambda catalog: catalog.post(f"/v1/table/{_TABLE}/branches/create", json={"name": name})


@pytest.mark.parametrize(
    ("ask", "answer"),
    [
        pytest.param(lambda catalog: catalog.post(f"/v1/table/{_TABLE}/branches/list", json={}), (200, None), id="listed nowhere"),
        pytest.param(
            lambda catalog: catalog.post(f"/v1/table/{_TABLE}/insert", params={"branch": _BRANCH}, content=_rows(11), headers=_ARROW),
            (404, 22),
            id="opened by no write",
        ),
        pytest.param(_create(_BRANCH), (409, 19), id="its name is not created over"),
        pytest.param(_create("team"), (409, 19), id="no branch is created around it"),
        pytest.param(_create(f"{_BRANCH}/x"), (409, 19), id="no branch is created inside it"),
        pytest.param(lambda catalog: catalog.post(_RESTORE, json={"name": "never"}), (404, 22), id="a name never deleted is not restored"),
    ],
)
def test_a_deleted_branch_is_a_missing_one_whose_directory_is_still_held(
    ask: Callable[[httpx.Client], httpx.Response], answer: tuple[int, int | None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200

        answered = ask(catalog)

        assert (answered.status_code, answered.json().get("code"), answered.json().get("branches", {})) == (*answer, {})


def test_a_deleted_branch_outlives_the_cleanup_of_the_parent_it_was_cut_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        # The parent stops reading the files the branch was cut on, and its history is reclaimed as maintenance reclaims it.
        assert catalog.post(f"/v1/table/{_TABLE}/insert", params={"mode": "overwrite"}, content=_rows(7), headers=_ARROW).status_code == 200
        lance.dataset(str(_root(catalog))).cleanup_old_versions(older_than=timedelta(0), delete_unverified=True, error_if_tagged_old_versions=False)

        restored = catalog.post(_RESTORE, json={"name": _BRANCH})

        assert (restored.status_code, _branch_ids(catalog)) == (200, [1, 2, 10])


def test_a_branch_a_deleted_one_was_cut_from_is_not_deleted_while_that_one_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(f"/v1/table/{_TABLE}/branches/create", json={"name": "fork", "from_branch": _BRANCH}).status_code == 200
        assert catalog.post(_DELETE, json={"name": "fork"}).status_code == 200

        refused = catalog.post(_DELETE, json={"name": _BRANCH})

        assert (refused.status_code, refused.json()["code"], "the deleted branch 'fork' was cut from it" in refused.json()["detail"]) == (409, 19, True)


@pytest.mark.parametrize(
    ("grace_days", "hiding", "purge"),
    [
        pytest.param("0", "true", None, id="the warehouse keeps nothing"),
        pytest.param("1", "false", None, id="hiding branches is switched off"),
        pytest.param("1", "true", "true", id="the caller asks for it gone now"),
    ],
)
def test_a_branch_delete_that_keeps_nothing_destroys_the_branch_at_once(
    grace_days: str, hiding: str, purge: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANCE_BRANCH_TRASH_ENABLED", hiding)
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch, grace_days=grace_days) as catalog:
        kept = _root(catalog) / "tree" / _BRANCH

        deleted = catalog.post(_DELETE, params={} if purge is None else {"purge": purge}, json={"name": _BRANCH})

        assert (deleted.status_code, kept.exists(), catalog.post(_RESTORE, json={"name": _BRANCH}).status_code) == (200, False, 404)


def test_a_deleted_branch_past_its_deadline_is_deleted_for_good(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    from catalog.api import branch_trash

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        root = _root(catalog)

        ticked = catalog_tick(str(catalog.base_url), branch_trash.tick, clock=_later)

        left = ((root / "tree" / _BRANCH).exists(), list(lance.dataset(str(root)).tags.list()), _hidden(catalog_database.url))
        assert (ticked.purged, ticked.failed, left, catalog.post(_RESTORE, json={"name": _BRANCH}).status_code) == (1, 0, (False, [], []), 404)


def test_a_deleted_branch_inside_its_grace_period_is_left_by_the_tick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from catalog.api import branch_trash

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200

        ticked = catalog_tick(str(catalog.base_url), branch_trash.tick)

        assert (ticked.purged, catalog.post(_RESTORE, json={"name": _BRANCH}).status_code, _branch_ids(catalog)) == (0, 200, [1, 2, 10])


def _branch_events(database_url: str, *, after: int) -> list[dict[str, Any]]:
    """Each branch deleted or created the catalog owed the bus after the row ``after``, in the order it owed them."""
    with psycopg.connect(database_url) as connection:
        bodies = connection.execute("SELECT body FROM rask.events_owed WHERE seq > %s ORDER BY seq", (after,)).fetchall()
    events = [json.loads(body)["data"] for (body,) in bodies]
    return [event for event in events if event.get("action") in ("table_branch_created", "table_branch_deleted")]


def _branch_news(database_url: str, *, after: int) -> list[tuple[str, str]]:
    """:func:`_branch_events` as the action and the branch of each."""
    return [(event["action"], event["extra"]["branch"]) for event in _branch_events(database_url, after=after)]


def _last_owed(database_url: str) -> int:
    with psycopg.connect(database_url) as connection:
        ((seq,),) = connection.execute("SELECT coalesce(max(seq), 0) FROM rask.events_owed").fetchall()
    return seq


def _hidden(database_url: str) -> list[tuple[str, str | None]]:
    """Each row the catalog's database keeps of a hidden branch: its name and the step a request owes it."""
    with psycopg.connect(database_url) as connection:
        return connection.execute("SELECT name, owed_step FROM rask.hidden_branches ORDER BY name").fetchall()


def _owed_by_a_request_that_died(database_url: str, step: str) -> None:
    """Leave every hidden-branch row owing ``step`` to a request that stopped longer ago than any request's lease."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute("UPDATE rask.hidden_branches SET owed_step = %s, owed_by = 'died', owed_since = clock_timestamp() - interval '1 hour'", (step,))


def _reference(catalog: httpx.Client) -> Path:
    return _root(catalog) / "_refs" / "branches" / "team%2Fwork.json"


def _cut_before_the_tag(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """What a delete writes before its tag, the row owing the hide, and nothing after."""
    uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute("INSERT INTO rask.governed_objects (object_uuid, kind) VALUES (%s, 'table') ON CONFLICT DO NOTHING", (uuid,))
        connection.execute(
            "INSERT INTO rask.hidden_branches (table_uuid, name, location, reference, parent_version, tag, dropped_by, dropped_at, deadline,"
            " owed_step, owed_by, owed_since) VALUES (%s, %s, %s, %s, 1, 'rask.trash.x', 'alice', now(), now() + interval '1 day', 'hide', 'died',"
            " clock_timestamp() - interval '1 hour')",
            (uuid, _BRANCH, str(_root(catalog)), _reference(catalog).read_text()),
        )


def _cut_before_its_step_was_cleared(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A delete that tagged the cut point and took the reference file away, and stopped before it cleared its step."""
    assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
    _owed_by_a_request_that_died(database_url, "hide")


def _cut_then_destroyed(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A delete cut before its tag, then the branch destroyed by a delete that keeps nothing."""
    _cut_before_the_tag(catalog, database_url, monkeypatch)
    assert catalog.post(_DELETE, params={"purge": "true"}, json={"name": _BRANCH}).status_code == 200


def _restore_cut_before_its_tag_went(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A restore that put the reference file back and stopped before it released the tag."""
    reference = _reference(catalog).read_text()
    assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
    _owed_by_a_request_that_died(database_url, "restore")
    _reference(catalog).write_text(reference)


def _restore_cut_past_its_deadline(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """That restore, its branch's deadline passed since: the restore door would refuse it now."""
    _restore_cut_before_its_tag_went(catalog, database_url, monkeypatch)
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            "UPDATE rask.hidden_branches SET dropped_at = clock_timestamp() - interval '2 days', deadline = clock_timestamp() - interval '1 minute'"
        )


def _restore_cut_then_an_erasure_recorded(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """That restore, then an erasure recorded while another branch step held the table's history, so its own delete of
    the table's hidden branches did not run and the erasure is still in flight."""
    from catalog.core.config import get_settings
    from catalog.services import table_claims
    from lakehouse.records.history_fences import HistoryWork, TableHistory

    _restore_cut_before_its_tag_went(catalog, database_url, monkeypatch)
    store = table_claims.claim_store(get_settings())
    uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
    history = TableHistory(control_root=store.control_root, storage_options=store.storage_options, table_uuid=uuid)
    token = history.take(HistoryWork.BRANCH)
    assert catalog.post(_ERASURE, json={"predicate": "id = 2"}).status_code == 202
    history.release(token)


def _writable(catalog: httpx.Client) -> object:
    written = catalog.post(f"/v1/table/{_TABLE}/insert", params={"branch": _BRANCH}, content=_rows(11), headers=_ARROW)
    return written.status_code, _branch_ids(catalog)


def _restorable(catalog: httpx.Client) -> object:
    return catalog.post(_RESTORE, json={"name": _BRANCH}).status_code, _branch_ids(catalog)


def _readable(catalog: httpx.Client) -> object:
    return _branch_ids(catalog)


def _gone(catalog: httpx.Client) -> object:
    return catalog.post(_RESTORE, json={"name": _BRANCH}).status_code, _BRANCH in lance.dataset(str(_root(catalog))).branches.list()


@pytest.mark.parametrize(
    ("cut", "rows", "tags", "probe", "left"),
    [
        pytest.param(_cut_before_the_tag, [], 0, _writable, (200, [1, 2, 10, 11]), id="hide cut before its tag: undone, the branch stands"),
        pytest.param(_cut_before_its_step_was_cleared, [(_BRANCH, None)], 1, _restorable, (200, [1, 2, 10]), id="hide cut after the reference went: kept"),
        pytest.param(_cut_then_destroyed, [], 0, _gone, (404, False), id="hide cut, then destroyed: ended, nothing comes back"),
        pytest.param(_restore_cut_before_its_tag_went, [], 0, _readable, [1, 2, 10], id="restore cut: completed, the branch stands"),
        pytest.param(_restore_cut_past_its_deadline, [], 0, _gone, (404, False), id="restore cut past its deadline: deleted for good"),
        pytest.param(_restore_cut_then_an_erasure_recorded, [], 0, _gone, (409, False), id="restore cut while an erasure is in flight: deleted for good"),
    ],
)
def test_a_step_on_a_deleted_branch_cut_part_way_is_completed_or_undone(  # noqa: PLR0913 — the case and what it leaves
    cut: Callable[[httpx.Client, str, pytest.MonkeyPatch], None],
    rows: list[tuple[str, str | None]],
    tags: int,
    probe: Callable[[httpx.Client], object],
    left: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    from catalog.api import branch_trash

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        cut(catalog, catalog_database.url, monkeypatch)

        ticked = catalog_tick(str(catalog.base_url), branch_trash.tick)

        settled = (ticked.settled, ticked.failed, _hidden(catalog_database.url), len(lance.dataset(str(_root(catalog))).tags.list()))
        assert (settled, probe(catalog)) == ((1, 0, rows, tags), left)


def _held_by_another_branch_step(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another request's branch create, delete or restore holding the table's history, as a hide in flight does."""
    from catalog.core.config import get_settings
    from catalog.services import table_claims
    from lakehouse.records.history_fences import HistoryWork, TableHistory

    store = table_claims.claim_store(get_settings())
    uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
    TableHistory(control_root=store.control_root, storage_options=store.storage_options, table_uuid=uuid).take(HistoryWork.BRANCH)


def _held_by_the_timer(catalog: httpx.Client, database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The branch-trash timer, or an erasure, deleting or bringing back a hidden branch of the table."""
    from catalog.core.config import get_settings
    from catalog.services import table_claims
    from lakehouse.records.history_fences import HistoryWork, TableHistory

    store = table_claims.claim_store(get_settings())
    uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
    TableHistory(control_root=store.control_root, storage_options=store.storage_options, table_uuid=uuid).take(HistoryWork.HIDDEN)


def _destroying_delete(catalog: httpx.Client) -> httpx.Response:
    return catalog.post(_DELETE, params={"purge": "true"}, json={"name": _BRANCH})


def _recoverable_delete(catalog: httpx.Client) -> httpx.Response:
    return catalog.post(_DELETE, json={"name": _BRANCH})


def _deregister(catalog: httpx.Client) -> httpx.Response:
    return catalog.post(f"/v1/table/{_TABLE}/deregister", json={})


@pytest.mark.parametrize(
    ("in_flight", "door"),
    [
        pytest.param(_held_by_another_branch_step, _destroying_delete, id="a destroying delete while another branch step holds the history"),
        pytest.param(_restore_cut_before_its_tag_went, _recoverable_delete, id="a recoverable delete while a restore owes the branch's row"),
        pytest.param(_held_by_another_branch_step, _deregister, id="a deregister while another branch step holds the history"),
        pytest.param(_held_by_the_timer, _deregister, id="a deregister while the timer works on a hidden branch"),
        pytest.param(_held_by_the_timer, _recoverable_delete, id="a recoverable delete while the timer works on a hidden branch"),
    ],
)
def test_a_door_ending_a_branch_another_request_is_still_working_on_is_refused(
    in_flight: Callable[[httpx.Client, str, pytest.MonkeyPatch], None],
    door: Callable[[httpx.Client], httpx.Response],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        in_flight(catalog, catalog_database.url, monkeypatch)

        refused = door(catalog)

        assert (refused.status_code, refused.json()["code"], _branch_ids(catalog)) == (409, 14, [1, 2, 10])


def _settled_by_the_timer(catalog: httpx.Client, database_url: str) -> None:
    """A delete cut before it cleared its step, read by a purge, then settled by the timer: the branch is hidden."""
    from catalog.api import branch_trash

    catalog_tick(str(catalog.base_url), branch_trash.tick)


def _restored_and_deleted_again(catalog: httpx.Client, database_url: str) -> None:
    """A deleted branch read by the timer, then restored and deleted again: its deadline is later than the one read."""
    assert catalog.post(_RESTORE, json={"name": _BRANCH}).status_code == 200
    assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200


@pytest.mark.parametrize(
    ("owed", "since", "due", "answer"),
    [
        pytest.param("hide", _settled_by_the_timer, False, (True, [], 0, 404), id="settled since: deleted for good"),
        pytest.param(None, _restored_and_deleted_again, True, (False, [(_BRANCH, None)], 1, 200), id="hidden again since: left until its new deadline"),
    ],
)
def test_a_purge_judges_the_row_as_it_stands_once_it_holds_the_tables_history(  # noqa: PLR0913 — the case and what it leaves
    owed: str | None,
    since: Callable[[httpx.Client, str], None],
    due: bool,
    answer: tuple[object, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    from catalog.api.dependencies import app_wire
    from catalog.api.ticks import Tick
    from catalog.services import hidden_branch_rows, table_claims
    from catalog.services.tables import hidden_branches
    from lakehouse.database import Database

    async def read(ctx: Tick) -> HiddenBranch:
        async with app_wire(ctx.request, "database", Database).reading() as session:
            (row,) = await hidden_branch_rows.of_table(session, uuid)
        return row

    async def purge_as_read(ctx: Tick) -> bool:
        purge = partial(
            hidden_branches.purge,
            table_claims.claim_store(ctx.settings),
            ctx.storage_options,
            app_wire(ctx.request, "database", Database),
            hidden=read_before,
            telling=hidden_branches.Telling(control=ctx.control, actor=None, table_name=None, namespace_uuid=None),
            due_by=read_before.deadline if due else None,
        )
        return await run_in_threadpool(purge)

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        if owed is not None:
            _owed_by_a_request_that_died(catalog_database.url, owed)
        read_before = catalog_tick(str(catalog.base_url), read)
        since(catalog, catalog_database.url)

        purged = catalog_tick(str(catalog.base_url), purge_as_read)

        left = (_hidden(catalog_database.url), len(lance.dataset(str(_root(catalog))).tags.list()))
        assert (purged, *left, catalog.post(_RESTORE, json={"name": _BRANCH}).status_code) == answer


def test_a_deleted_branch_whose_versions_are_gone_is_not_restored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        root = _root(catalog)
        # What a destroying delete that outlived its hold leaves of a hidden branch: its row and tag, and no versions.
        for manifest in (root / "tree" / _BRANCH / "_versions").iterdir():
            manifest.unlink()

        refused = catalog.post(_RESTORE, json={"name": _BRANCH})

        dataset = lance.dataset(str(root))
        left = (list(dataset.branches.list()), _hidden(catalog_database.url), len(dataset.tags.list()))
        assert (refused.status_code, *left) == (404, [], [], 0)


def test_a_branch_inside_a_deleted_one_whose_versions_are_gone_stays_kept_whatever_stops_the_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import branch_trash

    inner = f"{_BRANCH}/x"
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        # Cut from main by a client writing the table directly, since the doors refuse a branch inside another.
        dataset = lance.dataset(str(_root(catalog)))
        dataset.create_branch(inner, dataset.version)
        assert catalog.post(_DELETE, json={"name": inner}).status_code == 200
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        root = _root(catalog)
        for manifest in (root / "tree" / _BRANCH / "_versions").iterdir():
            manifest.unlink()
        unrefused = Tags.delete

        def refused(tags: Tags, tag: str) -> None:
            raise OSError("the store refused the delete")

        monkeypatch.setattr(Tags, "delete", refused)
        assert catalog.post(_RESTORE, json={"name": _BRANCH}).status_code == 503
        monkeypatch.setattr(Tags, "delete", unrefused)
        with psycopg.connect(catalog_database.url, autocommit=True) as connection:
            connection.execute("UPDATE rask.hidden_branches SET owed_since = clock_timestamp() - interval '1 hour' WHERE owed_step IS NOT NULL")

        catalog_tick(str(catalog.base_url), branch_trash.tick)

        dataset = lance.dataset(str(root))
        assert (list(dataset.branches.list()), _hidden(catalog_database.url), len(dataset.tags.list())) == ([], [(inner, None)], 1)


def test_an_undropped_table_keeps_its_deleted_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/drop", json={}).status_code == 200
        assert catalog.post(f"/management/v1/table/{_TABLE}/undrop", json={}).status_code == 200

        restored = catalog.post(_RESTORE, json={"name": _BRANCH})

        assert (restored.status_code, _branch_ids(catalog)) == (200, [1, 2, 10])


def test_a_tables_ending_deletes_its_deleted_branches_with_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    from tests import seeding

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
        root = _root(catalog)
        assert catalog.post(f"/v1/table/{_TABLE}/drop", json={}).status_code == 200
        seeding.age_trash(catalog_database.url, uuid, by=timedelta(days=30))
        assert catalog.post(f"/management/v1/trash/table/{uuid}/release", json={}).status_code == 200
        # What the trash task deletes before the end: the table's bytes.
        shutil.rmtree(root)

        ended = catalog.delete(f"/management/v1/trash/table/{uuid}")

        assert (ended.status_code, _hidden(catalog_database.url)) == (200, [])


def test_a_deleted_branch_past_its_deadline_is_not_restored_before_it_is_deleted_for_good(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from catalog.api.dependencies import get_clock
    from catalog.main import app

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        monkeypatch.setitem(app.dependency_overrides, get_clock, lambda: _later)

        restored = catalog.post(_RESTORE, json={"name": _BRANCH})

        assert (restored.status_code, restored.json()["code"]) == (409, 19)


@pytest.mark.parametrize(
    ("asked_at", "listed"),
    [
        pytest.param(datetime(2026, 11, 25, 11, 59, tzinfo=UTC), [_BRANCH], id="inside its deadline"),
        pytest.param(datetime(2026, 11, 25, 12, tzinfo=UTC), [], id="at its deadline, where a restore is refused"),
    ],
)
def test_a_tables_deleted_branches_are_listed_until_their_deadline(
    asked_at: datetime, listed: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from catalog.api.dependencies import get_clock
    from catalog.main import app

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        monkeypatch.setitem(app.dependency_overrides, get_clock, lambda: lambda: datetime(2026, 11, 24, 12, tzinfo=UTC))
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        monkeypatch.setitem(app.dependency_overrides, get_clock, lambda: lambda: asked_at)

        answered = catalog.post(f"/management/v1/table/{_TABLE}/branches/deleted/list", json={})

        kept = {"name": _BRANCH, "parent_branch": None, "parent_version": 1, "deleted_at": "2026-11-24T12:00:00Z", "expires_at": "2026-11-25T12:00:00Z"}
        assert (answered.status_code, answered.json()) == (200, {"branches": [kept for _ in listed]})


@pytest.mark.parametrize("door", ["tags/create", "tags/update", "tags/delete"])
def test_the_tag_holding_a_deleted_branchs_cut_point_is_the_catalogs_own(door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        (held,) = lance.dataset(str(_root(catalog))).tags.list()

        answered = catalog.post(f"/v1/table/{_TABLE}/{door}", json={"tag": held, "version": 1})

        assert (held.startswith("rask.trash."), answered.status_code, answered.json()["code"]) == (True, 400, 13)


def test_recording_an_erasure_deletes_the_tables_deleted_branches_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        kept = _root(catalog) / "tree" / _BRANCH
        kept_before = kept.exists()

        recorded = catalog.post(_ERASURE, json={"predicate": "id = 10"})

        restored = catalog.post(_RESTORE, json={"name": _BRANCH})
        assert (kept_before, recorded.status_code, kept.exists(), _hidden(catalog_database.url), restored.status_code) == (True, 202, False, [], 409)


def test_a_verification_the_catalog_refuses_deletes_no_deleted_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        obligation = catalog.post(_ERASURE, json={"predicate": "id = 10"}).json()["obligation_id"]
        # A delete that decided before the erasure was recorded and hid its branch after: the row, and no reference file.
        root = _root(catalog)
        _cut_before_the_tag(catalog, catalog_database.url, monkeypatch)
        with psycopg.connect(catalog_database.url, autocommit=True) as connection:
            connection.execute("UPDATE rask.hidden_branches SET owed_step = NULL, owed_by = NULL, owed_since = NULL")
        (root / "_refs" / "branches" / "team%2Fwork.json").unlink()

        refused = catalog.post(f"{_ERASURE}/{obligation}/verify", json={"predicate": "id = 11"})

        assert (refused.status_code, (root / "tree" / _BRANCH).exists(), _hidden(catalog_database.url)) == (400, True, [(_BRANCH, None)])


def _an_open_obligation(catalog: httpx.Client) -> None:
    assert catalog.post(_ERASURE, json={"predicate": "id = 10"}).status_code == 202


def _a_scheduled_release(catalog: httpx.Client) -> None:
    from catalog.core.config import get_settings
    from catalog.services import erasure_release

    settings = get_settings()
    uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
    release = erasure_release.new_release(
        [], release_id="r1", table=_TABLE, table_uuid=uuid, location=str(_root(catalog)), requested_by=None, notified=[], due_at=_later()
    )
    erasure_release.schedule(settings.registry_root, settings.storage_options(), release)


@pytest.mark.parametrize("in_flight", [_an_open_obligation, _a_scheduled_release])
def test_a_branch_deleted_while_an_erasure_is_in_flight_is_destroyed_at_once(
    in_flight: Callable[[httpx.Client], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        kept = _root(catalog) / "tree" / _BRANCH
        in_flight(catalog)

        deleted = catalog.post(_DELETE, json={"name": _BRANCH})

        assert (deleted.status_code, kept.exists()) == (200, False)


def test_a_deregistered_table_keeps_no_deleted_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        root = _root(catalog)

        deregistered = catalog.post(f"/v1/table/{_TABLE}/deregister", json={})

        assert (deregistered.status_code, (root / "tree" / _BRANCH).exists(), list(lance.dataset(str(root)).tags.list())) == (200, False, [])


def test_a_deregister_whose_purge_the_store_refuses_leaves_the_table_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200

        def refused(tags: Tags, tag: str) -> None:
            raise OSError("the store refused the delete")

        monkeypatch.setattr(Tags, "delete", refused)

        deregister = catalog.post(f"/v1/table/{_TABLE}/deregister", json={})

        # A server error closes the connection, so the next request opens one of its own.
        with httpx.Client(base_url=catalog.base_url, timeout=60) as fresh:
            described = fresh.post(f"/v1/table/{_TABLE}/describe", json={"vend_credentials": False})
        assert (deregister.status_code >= 500, described.status_code, _hidden(catalog_database.url)) == (True, 200, [(_BRANCH, "purge")])


def test_a_branch_step_arriving_while_a_deregister_ends_the_tables_rows_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    from catalog.core.config import get_settings
    from catalog.services import object_endings, table_claims
    from lakehouse.records.history_fences import HistoryFencedError, HistoryWork, TableHistory

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        store = table_claims.claim_store(get_settings())
        uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
        history = TableHistory(control_root=store.control_root, storage_options=store.storage_options, table_uuid=uuid)
        rows_ended = object_endings._end_rows
        taken: list[str] = []

        async def a_branch_step_first(*args: Any, **kwargs: Any) -> None:
            # A branch delete that resolved the table before its detach, taking the history as the ending reaches its rows.
            try:
                history.take(HistoryWork.BRANCH)
                taken.append("taken")
            except HistoryFencedError:
                taken.append("refused")
            await rows_ended(*args, **kwargs)

        monkeypatch.setattr(object_endings, "_end_rows", a_branch_step_first)

        deregister = catalog.post(f"/v1/table/{_TABLE}/deregister", json={})

        assert (deregister.status_code, taken) == (200, ["refused"])


async def _on_one_thread[R](tick: Callable[[Any], Awaitable[R]], ctx: Any) -> R:
    """``tick`` with the loop's threadpool cut to one token."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    tokens = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        return await tick(ctx)
    finally:
        limiter.total_tokens = tokens


_DELETED = [("table_branch_deleted", _BRANCH)]
_CREATED = [("table_branch_created", _BRANCH)]


@pytest.mark.parametrize(
    ("door", "outcome", "then", "answered", "left"),
    [
        pytest.param(_DELETE, "failed", "tick", 503, (_DELETED, [(_BRANCH, None)]), id="a hide whose step failed: the timer keeps it"),
        pytest.param(_DELETE, "failed", "erasure", 503, (_DELETED, []), id="a hide whose step failed: an erasure keeps it, then deletes it for good"),
        pytest.param(_DELETE, "unknown", "tick", 200, (_DELETED, [(_BRANCH, None)]), id="a hide whose step landed unseen"),
        pytest.param(_DELETE, "unknown, unread", "tick", 503, (_DELETED, [(_BRANCH, None)]), id="a hide whose step landed unseen and unread"),
        pytest.param(_RESTORE, "unknown", "tick", 200, (_CREATED, []), id="a restore whose end landed unseen"),
        pytest.param(_RESTORE, "unknown, unread", "tick", 503, (_CREATED, []), id="a restore whose end landed unseen and unread"),
    ],
)
def test_a_branch_step_whose_last_row_write_is_not_answered_is_announced_once_as_it_landed(  # noqa: PLR0913 — the case and what it leaves
    door: str,
    outcome: str,
    then: str,
    answered: int,
    left: tuple[list[tuple[str, str]], list[tuple[str, str | None]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    from lance_namespace import InternalError, ServiceUnavailableError

    from catalog.api import branch_trash
    from catalog.services import hidden_branch_rows
    from lakehouse.database import Database
    from lakehouse.problems.ns_errors import CommitOutcomeUnknownError

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch, announcing=True) as catalog:
        if door == _RESTORE:
            assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        before = _last_owed(catalog_database.url)
        written = "settle_step" if door == _DELETE else "end"
        real = getattr(hidden_branch_rows, written)
        committed, read = Database.write_blocking, Database.read_blocking
        ran: list[bool] = []
        unseen: list[bool] = []

        async def the_last_write(*args: Any, **kwargs: Any) -> bool:
            ran.append(True)
            if outcome == "failed":
                raise InternalError("the catalog's database failed the statement")
            return await real(*args, **kwargs)

        def unanswered(database: Database, change: Callable[..., Any]) -> Any:
            before_it = len(ran)
            answer = committed(database, change)
            if len(ran) > before_it:
                unseen.append(True)
                raise CommitOutcomeUnknownError("the commit's outcome is unknown")
            return answer

        def unread(database: Database, query: Callable[..., Any]) -> Any:
            if unseen and outcome == "unknown, unread":
                raise ServiceUnavailableError("the catalog's database did not answer")
            return read(database, query)

        monkeypatch.setattr(hidden_branch_rows, written, the_last_write)
        monkeypatch.setattr(Database, "write_blocking", unanswered)
        monkeypatch.setattr(Database, "read_blocking", unread)

        answer = catalog.post(door, json={"name": _BRANCH})

        monkeypatch.setattr(hidden_branch_rows, written, real)
        monkeypatch.setattr(Database, "write_blocking", committed)
        monkeypatch.setattr(Database, "read_blocking", read)
        if then == "erasure":
            assert catalog.post(_ERASURE, json={"predicate": "id = 10"}).status_code == 202
        else:
            with psycopg.connect(catalog_database.url, autocommit=True) as connection:
                connection.execute("UPDATE rask.hidden_branches SET owed_since = clock_timestamp() - interval '1 hour' WHERE owed_step IS NOT NULL")
            # On a threadpool of one token: a step that waited, on its worker thread, for work the pool runs would wait
            # for ever, and the tick would not answer in time.
            catalog_tick(str(catalog.base_url), partial(_on_one_thread, branch_trash.tick), timeout=60)
        assert (answer.status_code, _branch_news(catalog_database.url, after=before), _hidden(catalog_database.url)) == (answered, *left)


def test_a_deregister_whose_history_fence_the_store_will_not_delete_still_ends_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    from lakehouse.records import history_fences, object_records

    deleted = object_records.delete_record

    def refused_for_the_fence(control_root: str, storage_options: Any, key: str) -> bool:
        if key.startswith(history_fences.PREFIX):
            raise OSError("the store refused the delete")
        return deleted(control_root, storage_options, key)

    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch) as catalog:
        monkeypatch.setattr(object_records, "delete_record", refused_for_the_fence)

        deregister = catalog.post(f"/v1/table/{_TABLE}/deregister", json={})

        described = catalog.post(f"/v1/table/{_TABLE}/describe", json={"vend_credentials": False})
        assert (deregister.status_code, described.status_code) == (200, 404)


_BOTH_BACK = ([_BRANCH, f"{_BRANCH}/x"], [_BRANCH, f"{_BRANCH}/x"], [], 0)


@pytest.mark.parametrize(
    ("refused_at", "stopped_on_the_timers_first_pass", "left"),
    [
        pytest.param(_BRANCH, None, _BOTH_BACK, id="the outer branch's tag"),
        pytest.param(f"{_BRANCH}/x", None, _BOTH_BACK, id="the inner branch's tag"),
        pytest.param(_BRANCH, "the inner branch's tag", _BOTH_BACK, id="the outer branch's tag, then the inner's on the timer's first pass"),
        pytest.param(
            _BRANCH,
            "the database",
            ([_BRANCH], [_BRANCH], [(f"{_BRANCH}/x", None)], 1),
            id="the outer branch's tag, then the database as the timer claims the inner: it stays kept",
        ),
    ],
)
def test_a_restore_the_store_stops_part_way_is_finished_and_each_branch_back_is_announced_once(
    refused_at: str,
    stopped_on_the_timers_first_pass: str | None,
    left: tuple[list[str], list[str], list[tuple[str, str | None]], int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    from lance_namespace import InternalError

    from catalog.api import branch_trash
    from catalog.services import hidden_branch_rows, table_claims
    from catalog.services.hidden_branch_rows import tag_of

    def unread(*_args: object) -> str:
        raise OSError("the store did not answer the read of the table's claim")

    inner = f"{_BRANCH}/x"
    with _a_table_with_a_branch_holding_a_commit(tmp_path, monkeypatch, announcing=True) as catalog:
        # Cut from main by a client writing the table directly, since the doors refuse a branch inside another.
        dataset = lance.dataset(str(_root(catalog)))
        dataset.create_branch(inner, dataset.version)
        assert catalog.post(_DELETE, json={"name": inner}).status_code == 200
        assert catalog.post(_DELETE, json={"name": _BRANCH}).status_code == 200
        root = _root(catalog)
        uuid = catalog.post(f"/v1/table/{_TABLE}/describe", json={}).json()["properties"][UUID_PROPERTY]
        before = _last_owed(catalog_database.url)
        unrefused = Tags.delete

        def refusing(name: str | None) -> Callable[[Tags, str], None]:
            def refused(tags: Tags, tag: str) -> None:
                if name is not None and tag == tag_of(name):
                    raise OSError("the store refused the delete")
                unrefused(tags, tag)

            return refused

        monkeypatch.setattr(Tags, "delete", refusing(refused_at))
        assert catalog.post(_RESTORE, json={"name": _BRANCH}).status_code == 503
        # The timer names the table as it is named now; one it cannot read still names the table by its uuid.
        monkeypatch.setattr(table_claims, "current_name", unread)
        claim_restore = hidden_branch_rows.claim_restore

        async def unanswered(*_args: object, **_kwargs: object) -> list[object]:
            raise InternalError("the catalog's database failed the statement")

        for stopped_now in (stopped_on_the_timers_first_pass, None):
            monkeypatch.setattr(Tags, "delete", refusing(inner if stopped_now == "the inner branch's tag" else None))
            monkeypatch.setattr(hidden_branch_rows, "claim_restore", unanswered if stopped_now == "the database" else claim_restore)
            with psycopg.connect(catalog_database.url, autocommit=True) as connection:
                connection.execute("UPDATE rask.hidden_branches SET owed_since = clock_timestamp() - interval '1 hour' WHERE owed_step IS NOT NULL")
            catalog_tick(str(catalog.base_url), branch_trash.tick)

        dataset = lance.dataset(str(root))
        events = _branch_events(catalog_database.url, after=before)
        announced = [event["extra"]["branch"] for event in events if event["action"] == "table_branch_created"]
        assert {event["object_uuid"] for event in events} == {uuid}
        assert (announced, sorted(dataset.branches.list()), _hidden(catalog_database.url), len(dataset.tags.list())) == left
