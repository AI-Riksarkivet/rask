"""An undrop restores exactly the trashed table its caller names, by uuid when several held the name.

A dropped table's name is free at once, and a table created there is another one that holds none of its grants. An undrop is
refused with 409 while something else holds the name, or while another namespace stands where the table was dropped from,
since the caller may hold no grant on that one.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, LanceNamespace, ServiceUnavailableError

from catalog.api import owed_steps
from catalog.api.authz import object_grants
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import get_settings
from catalog.services.tables import registering
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.postgres_server import PostgresDatabase


def _ok(catalog: Any, path: str, caller: str = "alice", **kwargs: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and the request's keywords
    answer = catalog.client.post(path, headers={**catalog.bearer(caller), **kwargs.pop("headers", {})}, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
    return answer


def _create(catalog: Any, rows: int) -> str:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Create `lance_catalog$db$t` with `rows` rows and return its uuid."""
    body = encode_arrow_stream(pa.table({"id": pa.array(range(rows), pa.int64())}))
    _ok(catalog, "/v1/table/lance_catalog$db$t/create", content=body, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    return str(_ok(catalog, "/v1/table/lance_catalog$db$t/describe", json={}).json()["properties"][UUID_PROPERTY])


@pytest.fixture
def recoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A grace period, so a drop files a trash record rather than destroying the table."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")


@pytest.fixture
def estate(recoverable: None, governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's namespace `lance_catalog$db`."""
    assert governed_catalog.create_in_the_estate("alice", "db").status_code == 200
    return governed_catalog


def test_an_undrop_of_a_name_two_dropped_tables_held_asks_which_and_restores_the_one_named(estate: Any) -> None:  # noqa: ANN401
    first = _create(estate, rows=2)
    _ok(estate, "/management/v1/table/lance_catalog$db$t/access/grant", json={"user": "dex~bob", "relation": "reader"})
    dropped = _ok(estate, "/v1/table/lance_catalog$db$t/drop", json={})
    second = _create(estate, rows=3)
    tracked = _ok(estate, f"/v1/transaction/lance_catalog$db$t${first}/describe", json={}).json()
    _ok(estate, "/v1/table/lance_catalog$db$t/drop", json={})

    asked = estate.client.post("/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))
    restored = _ok(estate, f"/management/v1/table/lance_catalog$db$t/undrop?uuid={first}")

    assert dropped.json().get("transaction_id") == f"lance_catalog$db$t${first}", f"the drop did not name the deletion it queued: {dropped.text}"
    assert tracked["status"] == "Queued", f"the queued deletion did not describe as queued while another table held the name: {tracked}"
    assert (asked.status_code, first in asked.text, second in asked.text) == (409, True, True), asked.text
    assert restored.status_code == 200
    assert _ok(estate, "/v1/table/lance_catalog$db$t/describe", json={}).json()["properties"][UUID_PROPERTY] == first
    assert int(_ok(estate, "/v1/table/lance_catalog$db$t/count_rows", json={}).text) == 2
    assert estate.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=estate.bearer("bob")).status_code == 200, "the grant did not come back"


def _once(monkeypatch: pytest.MonkeyPatch, operation: str, act: Callable[[], object]) -> list[str]:
    """Run `act` right before the backend's first `operation` call, and return the operations it ran before."""
    call = native.call
    ran: list[str] = []

    def _after_the_act(ns: LanceNamespace, method: str, *args: object) -> object:
        if method == operation and not ran:
            ran.append(method)
            act()
        return call(ns, method, *args)

    monkeypatch.setattr(native, "call", _after_the_act)
    return ran


@pytest.mark.parametrize(
    ("dropped", "body", "operation", "rival"),
    [
        pytest.param("table/lance_catalog$db$t", {}, "register_table", "table", id="a-table-under-its-name"),
        pytest.param("namespace/lance_catalog$db", {"behavior": "Cascade"}, "create_namespace", "namespace", id="a-namespace-under-its-name"),
    ],
)
def test_an_undrop_raced_by_a_create_of_its_name_is_refused_and_keeps_the_drop(  # noqa: PLR0913 — the case's own columns
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
    dropped: str,
    body: dict[str, str],
    operation: str,
    rival: str,
) -> None:
    """The rival takes the name after the undrop found it free. What was dropped stays in the trash, restorable once the name
    is free again."""
    table = _create(estate, rows=2)
    _ok(estate, f"/v1/{dropped}/drop", json=body)
    ran = _once(monkeypatch, operation, lambda: _create(estate, rows=3) if rival == "table" else estate.create_in_the_estate("alice", "db"))

    refused = estate.client.post(f"/management/v1/{dropped}/undrop", headers=estate.bearer("alice"))

    assert ran == [operation], "the rival never landed inside the undrop"
    assert refused.status_code == 409, f"the undrop answered for an object another request created: {refused.status_code} {refused.text}"
    kept = seeding.read_trash(catalog_database.url, table)
    assert (kept is not None and kept["dropped_at"] is not None, kept and kept["owed_step"]) == (True, None), kept


def test_registering_a_trashed_table_again_does_not_take_the_name_from_its_undrop(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The registration arrives when the undrop is about to register the name. If it registered the name too, the undrop
    would answer that the table is back, and the registration's undo would then detach it."""
    lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}), str(tmp_path / "mine"), data_storage_version="2.2", enable_stable_row_ids=True)
    estate.store.write((estate.person("alice"), "registrar", estate.ESTATE))
    _ok(estate, "/v1/table/lance_catalog$db$t/register", json={"location": "mine"})
    table = str(_ok(estate, "/v1/table/lance_catalog$db$t/describe", json={}).json()["properties"][UUID_PROPERTY])
    _ok(estate, "/v1/table/lance_catalog$db$t/drop", json={})
    reached, undropped = threading.Event(), threading.Event()
    register = partial(estate.client.post, "/v1/table/lance_catalog$db$t/register", json={"location": "mine"}, headers=estate.bearer("alice"))
    call = native.call

    def _held_before_it_detaches(ns: LanceNamespace, method: str, *args: object) -> object:
        if method == "deregister_table":
            reached.set()
            assert undropped.wait(30), "the undrop never answered"
        return call(ns, method, *args)

    monkeypatch.setattr(native, "call", _held_before_it_detaches)
    with ThreadPoolExecutor(max_workers=1) as rival:
        sent: list[Future[Any]] = []

        def _until_the_rival_stands() -> None:
            sent.append(rival.submit(register))
            sent[0].add_done_callback(lambda _answered: reached.set())
            assert reached.wait(30), "the registration never answered"

        _once(monkeypatch, "register_table", _until_the_rival_stands)
        restored = estate.client.post("/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))
        undropped.set()
        registered = sent[0].result()

    described = estate.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=estate.bearer("alice"))
    assert (restored.status_code, described.status_code) == (200, 200), f"the undrop lost its name: {restored.text} {described.text}"
    assert described.json()["properties"][UUID_PROPERTY] == table
    assert (registered.status_code, registered.json()["code"]) == (400, 13), registered.text


_SUB = "/v1/namespace/lance_catalog$db$sub"
#: A trashed table of the namespace `sub`, and a trashed namespace of it that a cascade dropped with its table.
_UNDER_SUB = {"table": "table/lance_catalog$db$sub$t", "namespace": "namespace/lance_catalog$db$sub$deep"}


def _dropped_under_sub(estate: Any, database: PostgresDatabase, kind: str) -> list[tuple[Any, None]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Make and drop the `kind` object of `_UNDER_SUB`, and return each row the trash holds, none owing a step."""
    _ok(estate, f"{_SUB}/create", json={})
    if kind == "namespace":
        _ok(estate, f"/v1/{_UNDER_SUB[kind]}/create", json={})
    _ok(estate, f"/v1/table/{'lance_catalog$db$sub$t' if kind == 'table' else 'lance_catalog$db$sub$deep$t'}/declare", json={})
    _ok(estate, f"/v1/{_UNDER_SUB[kind]}/drop", json={} if kind == "table" else {"behavior": "Cascade"})
    return [(row["object_uuid"], None) for row in seeding.trashed(database.url)]


def _steps_owed(database: PostgresDatabase) -> list[tuple[Any, str | None]]:
    return [(row["object_uuid"], row["owed_step"]) for row in seeding.trashed(database.url)]


def _replace_sub(estate: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """End the namespace `sub` and make another under its name."""
    with estate.holding((estate.person("alice"), "owner", estate.ESTATE)):
        _ok(estate, f"{_SUB}/drop", json={})
    _ok(estate, f"{_SUB}/create", json={})


@pytest.mark.parametrize(
    ("kind", "operation", "registers"),
    [
        pytest.param("table", "register_table", True, id="a-table"),
        pytest.param("namespace", "create_namespace", True, id="a-namespace"),
        pytest.param("namespace", "create_namespace", False, id="a-namespace-whose-table-then-does-not-register"),
    ],
)
def test_an_undrop_raced_by_its_namespaces_drop_and_re_create_restores_nothing(  # noqa: PLR0913 — the case's own columns
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
    kind: str,
    operation: str,
    registers: bool,
) -> None:
    """The namespace is replaced after the undrop judged it and before it records the object. The caller was never judged on
    the new one, so the object goes back to the trash, however far the undrop got."""
    trashed = _dropped_under_sub(estate, catalog_database, kind)
    ran = _once(monkeypatch, operation, lambda: _replace_sub(estate))
    if not registers:

        async def _unanswered(*_args: object, **_kwargs: object) -> None:
            raise ServiceUnavailableError("the catalog's database did not answer")

        monkeypatch.setattr(registering, "take_the_location_back", _unanswered)

    refused = estate.client.post(f"/management/v1/{_UNDER_SUB[kind]}/undrop", headers=estate.bearer("alice"))

    assert ran == [operation], "the rival never landed inside the undrop"
    assert (refused.status_code, refused.json().get("code")) == (409, ConcurrentModificationError.code), refused.text
    assert _steps_owed(catalog_database) == trashed, "the refused undrop did not give the object back to the trash"
    # A drop without Cascade is refused while anything stands in the namespace.
    _ok(estate, f"{_SUB}/drop", json={})


async def _cascade_question_unanswered(*_args: object, **_kwargs: object) -> None:
    raise ServiceUnavailableError("the catalog's database did not answer")


@pytest.mark.parametrize("kind", ["table", "namespace"])
def test_an_undrop_whose_question_is_not_answered_leaves_its_object_restorable_at_once(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
    kind: str,
) -> None:
    """An undrop that cannot ask what stands above its object answers 503. It detaches what it registered and gives up its
    claim, so the next undrop has no lease to wait out."""
    trashed = _dropped_under_sub(estate, catalog_database, kind)
    undrop = f"/management/v1/{_UNDER_SUB[kind]}/undrop"

    with monkeypatch.context() as during:
        during.setattr(object_grants, "require_no_drop_above", _cascade_question_unanswered)
        unanswered = estate.client.post(undrop, headers=estate.bearer("alice"))
    left = _steps_owed(catalog_database)
    again = estate.client.post(undrop, headers=estate.bearer("alice"))

    assert (unanswered.status_code, left) == (503, trashed), unanswered.text
    assert (again.status_code, _steps_owed(catalog_database)) == (200, []), again.text


@pytest.mark.parametrize("replaced", [True, False], ids=["its-namespace-replaced", "its-namespace-standing"])
@pytest.mark.parametrize("kind", ["table", "namespace"])
def test_an_undrop_its_request_left_owed_is_asked_its_question_before_the_catalog_restores_it(  # noqa: PLR0913 — the case's own columns
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
    kind: str,
    replaced: bool,
) -> None:
    """An undrop that could neither ask nor undo leaves a claim on what it registered. The catalog later asks the same
    question and restores the object or returns it to the trash. Until then a resend is not told the undrop landed."""
    trashed = _dropped_under_sub(estate, catalog_database, kind)
    undrop = partial(
        estate.client.post,
        f"/management/v1/{_UNDER_SUB[kind]}/undrop",
        headers={**estate.bearer("alice"), "Idempotency-Key": "0197b6e0-8f3a-7c11-9b1a-3c1c5a2f0a11"},
    )
    call = native.call

    def _not_undone(ns: LanceNamespace, method: str, *args: object) -> object:
        if method in ("deregister_table", "drop_namespace"):
            raise ServiceUnavailableError("the store did not answer")
        return call(ns, method, *args)

    with monkeypatch.context() as during:

        def _unanswered_from_here() -> None:
            during.setattr(native, "call", call)
            if replaced:
                _replace_sub(estate)
            during.setattr(native, "call", _not_undone)
            during.setattr(object_grants, "require_no_drop_above", _cascade_question_unanswered)

        _once(during, "register_table" if kind == "table" else "create_namespace", _unanswered_from_here)
        undrop()
    owed = [(uuid, "undrop") for uuid, _ in trashed]
    assert _steps_owed(catalog_database) == owed, "an undrop neither judged nor undone left its claim on none of what it restored"
    resent = undrop()
    for uuid, _ in trashed:
        seeding.age_trash(catalog_database.url, str(uuid), by=timedelta(hours=1))
    tick = partial(estate.client.portal.call, owed_steps.tick, Tick(estate.client.app, get_settings()))

    with monkeypatch.context() as during:
        during.setattr(object_grants, "require_no_drop_above", _cascade_question_unanswered)
        # A retry settles a lapsed claim itself, and only on the same answer.
        estate.client.post(f"/management/v1/{_UNDER_SUB[kind]}/undrop", headers=estate.bearer("alice"))
        tick()
        waiting = _steps_owed(catalog_database)
    tick()

    assert (resent.status_code, resent.json().get("code")) == (409, ConcurrentModificationError.code), resent.text
    assert waiting == owed, "the catalog settled an undrop on a question nobody answered"
    assert _steps_owed(catalog_database) == (trashed if replaced else [])
    # A drop without Cascade is refused while anything stands in the namespace.
    emptied = estate.client.post(f"{_SUB}/drop", json={}, headers=estate.bearer("alice"))
    assert emptied.status_code == (200 if replaced else 409), emptied.text


def test_a_namespace_an_undrop_made_without_hearing_so_is_restored_by_the_catalog(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    """The backend creates the namespace and its answer is lost. The undrop keeps its claim, or a live namespace would stay
    marked dropped."""
    trashed = _dropped_under_sub(estate, catalog_database, "namespace")
    call = native.call

    def _made_unanswered(ns: LanceNamespace, method: str, *args: object) -> object:
        answer = call(ns, method, *args)
        if method == "create_namespace":
            raise ServiceUnavailableError("the store did not answer")
        return answer

    with monkeypatch.context() as during:
        during.setattr(native, "call", _made_unanswered)
        unanswered = estate.client.post(f"/management/v1/{_UNDER_SUB['namespace']}/undrop", headers=estate.bearer("alice"))
    for uuid, _ in trashed:
        seeding.age_trash(catalog_database.url, str(uuid), by=timedelta(hours=1))
    estate.client.portal.call(owed_steps.tick, Tick(estate.client.app, get_settings()))

    described = _ok(estate, f"/v1/{_UNDER_SUB['namespace']}/describe", json={}).json()["properties"][UUID_PROPERTY]
    assert unanswered.status_code == 503, unanswered.text
    assert described not in {str(uuid) for uuid, _ in _steps_owed(catalog_database)}, "the namespace stands and its row says dropped"


def test_a_namespace_undrop_does_not_take_a_create_under_way_for_its_own_table(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> None:
    """A create records the table's name under the rebuilt namespace just before the undrop registers its own table there. The
    name is the create's, so the namespace stands and the undrop's table stays in the trash."""
    table = _create(estate, rows=2)
    _ok(estate, "/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"})
    judged = object_grants.require_no_drop_above
    recorded, undropped = threading.Event(), threading.Event()

    async def _held_once_recorded(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the check's own arguments
        monkeypatch.setattr(object_grants, "require_no_drop_above", judged)
        recorded.set()
        assert await run_in_threadpool(undropped.wait, 30), "the undrop never answered"
        await judged(*args, **kwargs)

    monkeypatch.setattr(object_grants, "require_no_drop_above", _held_once_recorded)
    create = partial(
        estate.client.post,
        "/v1/table/lance_catalog$db$t/create",
        content=encode_arrow_stream(pa.table({"id": pa.array(range(3), pa.int64())})),
        headers={**estate.bearer("alice"), "Content-Type": ARROW_STREAM_MEDIA_TYPE},
    )
    with ThreadPoolExecutor(1) as rival:
        created: list[Future[Any]] = []

        def _until_the_rival_is_recorded() -> None:
            created.append(rival.submit(create))
            assert recorded.wait(30), "the rival create was never recorded"

        _once(monkeypatch, "register_table", _until_the_rival_is_recorded)
        refused = estate.client.post("/management/v1/namespace/lance_catalog$db/undrop", headers=estate.bearer("alice"))
        undropped.set()
        assert created[0].result().status_code == 200, created[0].result().text

    assert refused.status_code == 409, f"the undrop answered for a table another request created: {refused.status_code} {refused.text}"
    assert [str(kept["object_uuid"]) for kept in seeding.trashed(catalog_database.url)] == [table], "the table the undrop did not restore left the trash"


def test_a_second_undrop_leaves_the_claim_of_one_still_running(estate: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The second arrives while the first, its table registered, is judging what stands above it. Only the first may finish or
    give back its claim. It is refused in turn, and the table is restorable from the trash."""
    _create(estate, rows=2)
    _ok(estate, "/v1/table/lance_catalog$db$t/drop", json={})
    judged = object_grants.require_no_drop_above
    second: list[int] = []

    async def _fenced_after_a_second_undrop(*_args: object, **_kwargs: object) -> None:
        monkeypatch.setattr(object_grants, "require_no_drop_above", judged)
        undrop = partial(estate.client.post, "/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))
        second.append((await run_in_threadpool(undrop)).status_code)
        raise ConcurrentModificationError("a namespace above is being dropped by a cascade")

    monkeypatch.setattr(object_grants, "require_no_drop_above", _fenced_after_a_second_undrop)
    first = estate.client.post("/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))

    again = estate.client.post("/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))
    assert (first.status_code, again.status_code) == (409, 200), f"the refused undrop left nothing to restore: {again.text}"
    assert second == [409], "the second undrop answered for the first's claim"


@pytest.mark.parametrize("held", ["the-table's-name", "its-namespace's-name"])
def test_an_undrop_while_another_object_holds_its_name_or_its_namespaces_is_refused(estate: Any, held: str) -> None:  # noqa: ANN401
    table = _create(estate, rows=2)
    if held == "the-table's-name":
        _ok(estate, "/v1/table/lance_catalog$db$t/drop", json={})
        _create(estate, rows=3)
    else:
        cascaded = _ok(estate, "/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"})
        assert cascaded.json().get("transaction_id") == [f"lance_catalog$db$t${table}"], f"the cascade did not name the deletion it queued: {cascaded.text}"
        assert estate.create_in_the_estate("alice", "db").status_code == 200
    standing = estate.store.tuples()

    refused = estate.client.post("/management/v1/table/lance_catalog$db$t/undrop", headers=estate.bearer("alice"))

    assert refused.status_code == 409, refused.text
    assert estate.store.tuples() == standing, "a refused undrop changed a grant"


@pytest.mark.parametrize("ending", ["a-drop", "an-overwrite", "a-destroying-cascade"])
def test_ending_a_namespace_the_trash_holds_a_table_of_asks_for_the_recovery_window(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    """A trashed table is restored only into the namespace it was dropped from, so ending that namespace ends its undrop. mona
    is a modifier and is refused. alice ends it once she may skip the recovery window."""
    _create(estate, rows=2)
    _ok(estate, "/management/v1/namespace/lance_catalog$db/access/grant", json={"user": "dex~mona", "relation": "modifier"})
    estate.store.write((estate.person("mona"), "creator", estate.ESTATE))
    _ok(estate, "/v1/table/lance_catalog$db$t/drop", caller="mona", json={})
    if ending == "a-destroying-cascade":
        # A warehouse whose grace period was taken away since the drop: a cascade there destroys.
        monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "0")
        get_settings.cache_clear()
    path, body = {
        "a-drop": ("/v1/namespace/lance_catalog$db/drop", {}),
        "an-overwrite": ("/v1/namespace/lance_catalog$db/create", {"mode": "Overwrite"}),
        "a-destroying-cascade": ("/v1/namespace/lance_catalog$db/drop", {"behavior": "Cascade"}),
    }[ending]

    refused = estate.client.post(path, json=body, headers=estate.bearer("mona"))

    problem = refused.json()
    assert (refused.status_code, problem["code"], problem["type"], problem["holds"]) == (
        409,
        3,
        "https://lance.org/problems/heldintrasherror",
        ["lance_catalog$db$t"],
    ), refused.text
    with estate.holding((estate.person("alice"), "owner", estate.ESTATE)):
        _ok(estate, path, json=body)
