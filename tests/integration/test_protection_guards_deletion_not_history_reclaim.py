"""Protection stops a table or namespace from being ended or losing its name, until the caller sends `force=true`.

It does not stop the deletion of old versions, tags and branches (ADR 0150). Lance keeps a version for as long as a tag
names it, so a tag is what protects history.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import psycopg
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from catalog.core.config import get_settings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.postgres_server import PostgresDatabase


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
NAMESPACE = "lance_catalog$guarded"
TABLE = f"{NAMESPACE}$t"
#: Empty, so nothing but its protection stops a plain drop or an Overwrite create.
EMPTY = f"{NAMESPACE}$kept"


def _ipc(*ids: int) -> bytes:
    rows = pa.table({"id": pa.array(ids, pa.int64())})
    return encode_arrow_stream(rows)


def _arm(client: TestClient, kind: str, name: str) -> None:
    armed = client.post(f"/management/v1/{kind}/{name}/protection", json={"protected": True})
    assert (armed.status_code, armed.json().get("protected")) == (200, True), armed.text


def _standing(client: TestClient, kind: str, name: str) -> str | None:
    """The uuid describe answers for `name`, or `None` when nothing has the name."""
    described = client.post(f"/v1/{kind}/{name}/describe", json={})
    if described.status_code == 404:
        return None
    assert described.status_code == 200, described.text
    return str(described.json()["properties"][UUID_PROPERTY])


@pytest.fixture
def estate(real_ns_client: TestClient) -> TestClient:
    """The catalog, with namespace `guarded` holding the table `t` and the empty namespace `kept`."""
    client = real_ns_client
    for namespace in (NAMESPACE, EMPTY):
        made = client.post(f"/v1/namespace/{namespace}/create", json={})
        assert made.status_code == 200, made.text
    created = client.post(f"/v1/table/{TABLE}/create?mode=create", content=_ipc(1, 2), headers=ARROW)
    assert created.status_code == 200, created.text
    return client


@pytest.fixture
def protected(estate: TestClient) -> TestClient:
    """`guarded$t` protected at version 3, with version 1 tagged `release` and a branch `staging`."""
    for ids in ((3,), (4,)):
        appended = estate.post(f"/v1/table/{TABLE}/insert", content=_ipc(*ids), headers=ARROW)
        assert appended.status_code == 200, appended.text
    tagged = estate.post(f"/v1/table/{TABLE}/tags/create", json={"tag": "release", "version": 1})
    assert tagged.status_code == 200, tagged.text
    branched = estate.post(f"/v1/table/{TABLE}/branches/create", json={"name": "staging"})
    assert branched.status_code == 200, branched.text
    _arm(estate, "table", TABLE)
    return estate


@pytest.mark.parametrize(
    ("armed", "door", "body", "code"),
    [
        pytest.param(("table", TABLE), f"/v1/table/{TABLE}/drop", {}, 19, id="the-tables-drop"),
        pytest.param(("table", TABLE), f"/v1/table/{TABLE}/deregister", {}, 19, id="the-tables-deregister"),
        pytest.param(("table", TABLE), f"/v1/table/{TABLE}/rename", {"new_table_name": "u"}, 19, id="the-tables-rename"),
        pytest.param(("table", TABLE), f"/v1/namespace/{NAMESPACE}/drop", {"behavior": "Cascade"}, 19, id="a-cascade-over-the-table"),
        pytest.param(("namespace", EMPTY), f"/v1/namespace/{EMPTY}/drop", {}, 3, id="the-namespaces-drop"),
        pytest.param(("namespace", EMPTY), f"/v1/namespace/{EMPTY}/create", {"mode": "Overwrite"}, 3, id="the-namespaces-overwrite"),
    ],
)
def test_a_protected_object_refuses_each_door_that_ends_it_or_retires_its_name(
    estate: TestClient, armed: tuple[str, str], door: str, body: dict[str, Any], code: int
) -> None:
    """A cascade answers with the protected table's code, 19.

    The namespace's own code would read as "empty it first", and the caller would drop every other table for nothing.
    """
    kind, name = armed
    _arm(estate, kind, name)
    before = _standing(estate, kind, name)

    answer = estate.post(door, json=body)

    problem = answer.json()
    assert (answer.status_code, answer.headers["content-type"], problem["code"]) == (409, "application/problem+json", code), answer.text
    assert problem["detail"] == (
        f"{kind} '{name}' is protected against deletion. Pass force=true to override "
        "(protection only — the same authorization is still required), or clear the flag first."
    )
    assert problem.get("protected") == name, answer.text
    assert _standing(estate, kind, name) == before, f"{door} ended or replaced the protected {kind}"


@pytest.mark.parametrize(
    ("armed", "door", "body"),
    [
        pytest.param(("table", TABLE), f"/v1/table/{TABLE}/drop", {}, id="the-tables-drop"),
        pytest.param(("table", TABLE), f"/v1/namespace/{NAMESPACE}/drop", {"behavior": "Cascade"}, id="a-cascade-over-the-table"),
        pytest.param(("namespace", EMPTY), f"/v1/namespace/{EMPTY}/drop", {}, id="the-namespaces-drop"),
    ],
)
def test_force_ends_a_protected_object_and_the_ending_deletes_its_row(
    estate: TestClient, catalog_database: PostgresDatabase, armed: tuple[str, str], door: str, body: dict[str, Any]
) -> None:
    """A table's row stays, unprotected, until its files are deleted, because it tells maintenance where they are."""
    kind, name = armed
    _arm(estate, kind, name)

    answer = estate.post(door, params={"force": "true"}, json=body)

    assert answer.status_code == 200, answer.text
    assert _standing(estate, kind, name) is None, f"{door} left the {kind} standing"
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        left = superuser.execute("SELECT protected, residue FROM rask.governed_objects WHERE kind = %s", (kind,)).fetchall()
    assert left == ([(False, True)] if kind == "table" else []), "the ending left the object's row, or its protection"


@pytest.mark.parametrize(
    ("armed", "dropped", "body"),
    [
        pytest.param(("table", TABLE), ("table", TABLE), {}, id="the-tables-drop"),
        pytest.param(("namespace", NAMESPACE), ("namespace", NAMESPACE), {"behavior": "Cascade"}, id="the-namespaces-cascade"),
        pytest.param(("table", TABLE), ("namespace", NAMESPACE), {"behavior": "Cascade"}, id="a-cascade-over-the-table"),
    ],
)
def test_an_undrop_after_a_forced_recoverable_drop_restores_the_protection_it_overrode(
    estate: TestClient, monkeypatch: pytest.MonkeyPatch, armed: tuple[str, str], dropped: tuple[str, str], body: dict[str, Any]
) -> None:
    """`force=true` lets one drop through. It does not remove the protection, or who set it."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "1")
    get_settings.cache_clear()
    kind, name = armed
    _arm(estate, kind, name)
    armed_by = estate.get(f"/management/v1/{kind}/{name}/protection").json().get("set_by")
    dropped_kind, dropped_name = dropped
    gone = estate.post(f"/v1/{dropped_kind}/{dropped_name}/drop", params={"force": "true"}, json=body)
    assert gone.status_code == 200, gone.text

    undropped = estate.post(f"/management/v1/{dropped_kind}/{dropped_name}/undrop", json={})

    assert undropped.status_code == 200, undropped.text
    read = estate.get(f"/management/v1/{kind}/{name}/protection")
    assert (read.status_code, read.json()["protected"], read.json().get("set_by")) == (200, True, armed_by), read.text


def _history(client: TestClient) -> tuple[list[str], list[str], list[int]]:
    """The table's branches, its tags and the versions of main."""
    branches = client.post(f"/v1/table/{TABLE}/branches/list", json={})
    tags = client.post(f"/v1/table/{TABLE}/tags/list", json={})
    versions = client.post(f"/v1/table/{TABLE}/version/list", json={})
    for listed in (branches, tags, versions):
        assert listed.status_code == 200, listed.text
    return sorted(branches.json()["branches"]), sorted(tags.json()["tags"]), sorted(v["version"] for v in versions.json()["versions"])


@pytest.mark.parametrize(
    ("door", "body", "left"),
    [
        # The end of a range is not part of it, so this deletes version 2. Version 1 is tagged and 3 is the latest.
        pytest.param("version/delete", {"ranges": [{"start_version": 2, "end_version": 3}]}, (["staging"], ["release"], [1, 3]), id="version-delete"),
        pytest.param("tags/delete", {"tag": "release"}, (["staging"], [], [1, 2, 3]), id="tag-delete"),
        pytest.param("branches/delete", {"name": "staging"}, ([], ["release"], [1, 2, 3]), id="branch-delete"),
    ],
)
def test_a_protected_table_serves_the_door_that_reclaims_its_history(
    protected: TestClient, door: str, body: dict[str, Any], left: tuple[list[str], list[str], list[int]]
) -> None:
    answer = protected.post(f"/v1/table/{TABLE}/{door}", json=body)

    assert answer.status_code == 200, f"{door} refused a protected table: {answer.status_code} {answer.text}"
    assert _history(protected) == left


@pytest.fixture
def recoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dropped tables can be undropped for a week, and the catalog has two database connections, for two requests at once."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("first", "second", "answers", "left"),
    [
        pytest.param("drop", "protection", {"drop": (200, None), "protection": (409, 14)}, (None, False, True), id="the-drop-first"),
        *(
            pytest.param(
                "protection", removal, {"protection": (200, None), removal: (409, 19)}, ("stands", True, False), id=f"the-protection-before-a-{removal}"
            )
            for removal in ("drop", "deregister", "rename")
        ),
    ],
)
def test_a_protection_racing_a_step_that_takes_a_tables_name_away_never_leaves_a_protected_table_without_it(  # noqa: PLR0913 — the race and what it leaves
    recoverable: None,
    estate: TestClient,
    catalog_database: PostgresDatabase,
    first: str,
    second: str,
    answers: dict[str, tuple[int, int | None]],
    left: tuple[str | None, bool, bool],
) -> None:
    """Whichever reaches the table's row first decides. Otherwise a caller is told a table is protected that has lost its name.

    The test holds a lock on the row until both requests wait for it, so they go on in the order the case names.
    """
    uuid = _standing(estate, "table", TABLE)
    _arm(estate, "table", TABLE)
    assert estate.post(f"/management/v1/table/{TABLE}/protection", json={"protected": False}).status_code == 200
    doors = {
        "drop": lambda: estate.post(f"/v1/table/{TABLE}/drop", json={}),
        "deregister": lambda: estate.post(f"/v1/table/{TABLE}/deregister", json={}),
        "rename": lambda: estate.post(f"/v1/table/{TABLE}/rename", json={"new_table_name": "renamed"}),
        "protection": lambda: estate.post(f"/management/v1/table/{TABLE}/protection", json={"protected": True}),
    }
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        holder.execute("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %s FOR UPDATE", (uuid,))
        asked: dict[str, Any] = {first: pool.submit(doors[first])}
        until_waiting_on_a_lock(catalog_database, 1, unless=asked[first].done)
        asked[second] = pool.submit(doors[second])
        until_waiting_on_a_lock(catalog_database, 2, unless=lambda: asked[first].done() or asked[second].done())
        holder.commit()
        answered: dict[str, httpx.Response] = {door: answer.result(timeout=60) for door, answer in asked.items()}

    assert {door: (answer.status_code, answer.json().get("code")) for door, answer in answered.items()} == answers, {
        door: answer.text for door, answer in answered.items()
    }
    with psycopg.connect(catalog_database.url) as connection:
        row = connection.execute("SELECT protected, dropped_at IS NOT NULL FROM rask.governed_objects WHERE object_uuid = %s", (uuid,)).fetchone()
    standing = "stands" if _standing(estate, "table", TABLE) == uuid else None
    assert (standing, *(row or ())) == left
