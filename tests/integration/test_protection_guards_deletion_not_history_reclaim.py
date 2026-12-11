"""Deletion protection guards ending a table or a namespace, not reclaiming a table's history (ADR 0150, ADR 0230 §1).

A protection is an opt-in flag on the object's own row in the catalog's database, keyed by its uuid, and no row means
unprotected. A table's drop, deregister and rename (which retires the name every reader addresses it by), a namespace's
drop and an Overwrite create of it, and a cascade over a protected descendant each refuse 409, naming the protected
object (code 19 for a table, 3 for a namespace), and leave it as it stood. ``force=true`` turns that lock and nothing
else, and the ending deletes the object's row. A recoverable drop keeps the protection it overrode on the row, so its
undrop restores the object protected as it was.

Lance keeps a version while a tag names it and a branch's files while the branch stands, so deleting the tag or the
branch is what makes them reclaimable (`lance_docs/lance/guide/tags_and_branches.md:100-106`, `:258-260`), and Lance's
answer to "keep this" is a tag (`lance_docs/lance/guide/data_evolution.md:270-279`). `version/delete`, tag delete and
branch delete are therefore history reclaim, like `maintenance/run`, and authorization alone governs them (their rung,
`can_drop`, is `rungs.OWNER_SUFFIX_RELATION`'s): none reads the protection a drop consults.

Driven through the real catalog app on a real `dir` namespace with authorization off. Each object is protected through
the catalog's own door and read back through the catalog's doors; the rows an ending leaves are read from the catalog's
database as its superuser.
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
NAMESPACE = "lance_catalog$lh300"
TABLE = f"{NAMESPACE}$t"
#: An empty namespace beside the table, which a Restrict drop and an Overwrite create would end.
EMPTY = f"{NAMESPACE}$kept"


def _ipc(*ids: int) -> bytes:
    rows = pa.table({"id": pa.array(ids, pa.int64())})
    return encode_arrow_stream(rows)


def _arm(client: TestClient, kind: str, name: str) -> None:
    armed = client.post(f"/management/v1/{kind}/{name}/protection", json={"protected": True})
    assert (armed.status_code, armed.json().get("protected")) == (200, True), armed.text


def _standing(client: TestClient, kind: str, name: str) -> str | None:
    """The uuid of the table or namespace ``name`` names, as its describe door answers it, or ``None`` once it names none."""
    described = client.post(f"/v1/{kind}/{name}/describe", json={})
    if described.status_code == 404:
        return None
    assert described.status_code == 200, described.text
    return str(described.json()["properties"][UUID_PROPERTY])


@pytest.fixture
def estate(real_ns_client: TestClient) -> TestClient:
    """`lh300` holding the table `t` and the empty namespace `kept`."""
    client = real_ns_client
    for namespace in (NAMESPACE, EMPTY):
        made = client.post(f"/v1/namespace/{namespace}/create", json={})
        assert made.status_code == 200, made.text
    created = client.post(f"/v1/table/{TABLE}/create?mode=create", content=_ipc(1, 2), headers=ARROW)
    assert created.status_code == 200, created.text
    return client


@pytest.fixture
def protected(estate: TestClient) -> TestClient:
    """`lh300$t` at version 3, its version 1 tagged `release` and its head cut as the branch `staging`, then protected."""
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
    """Refused before the backend is called, so the object still stands under the uuid it had, which an Overwrite would
    have replaced. A cascade refuses as the protected descendant does: on a namespace that is not empty, the namespace's
    own code would read as "empty it and retry", which drops every unprotected sibling and still never passes it."""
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
    """Nothing is kept under a uuid no object will hold again (ADR 0230 §1): a namespace's row goes with it, and a
    destroyed table's is held, unprotected, only as what names its bytes to the purge, which ends it. The estate's one
    table keeps its own row while the empty namespace beside it is ended."""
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
    """``force=true`` turns the protection's lock for the drop and nothing else, so the object, or the descendant a cascade
    took past it, comes back from the trash protected, by whoever armed it."""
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
    """The table's branches, its tags and main's versions, as the catalog's list doors answer them."""
    branches = client.post(f"/v1/table/{TABLE}/branches/list", json={})
    tags = client.post(f"/v1/table/{TABLE}/tags/list", json={})
    versions = client.post(f"/v1/table/{TABLE}/version/list", json={})
    for listed in (branches, tags, versions):
        assert listed.status_code == 200, listed.text
    return sorted(branches.json()["branches"]), sorted(tags.json()["tags"]), sorted(v["version"] for v in versions.json()["versions"])


@pytest.mark.parametrize(
    ("door", "body", "left"),
    [
        # `[2, 3)` is version 2 alone, since a `VersionRange` ends exclusive: version 1 is tagged and 3 is the head.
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
    """Drops kept for a week, and the catalog's pool at two connections, for two requests held at once."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("first", "answers", "left"),
    [
        pytest.param("drop", {"drop": (200, None), "protection": (409, 14)}, (None, False, True), id="the-drop-first"),
        pytest.param("protection", {"protection": (200, None), "drop": (409, 19)}, ("stands", True, False), id="the-protection-first"),
    ],
)
def test_a_protection_and_a_drop_racing_on_one_table_never_leave_a_protected_table_dropped(  # noqa: PLR0913 — the race and what it leaves
    recoverable: None,
    estate: TestClient,
    catalog_database: PostgresDatabase,
    first: str,
    answers: dict[str, tuple[int, int | None]],
    left: tuple[str | None, bool, bool],
) -> None:
    """The drop's mark and the arming are one statement each on the table's row, so whichever the database takes first
    decides the other: a protection armed first refuses the drop, and a drop marked first refuses the arming, which
    would otherwise answer protected for a table in the trash. Both requests are real, each held on the row until the
    database reports it waiting, and let go in the order the case names."""
    uuid = _standing(estate, "table", TABLE)
    # The table's row, written by an arming and cleared again, for the test's own connection to hold.
    _arm(estate, "table", TABLE)
    assert estate.post(f"/management/v1/table/{TABLE}/protection", json={"protected": False}).status_code == 200
    doors = {
        "drop": lambda: estate.post(f"/v1/table/{TABLE}/drop", json={}),
        "protection": lambda: estate.post(f"/management/v1/table/{TABLE}/protection", json={"protected": True}),
    }
    second = next(door for door in doors if door != first)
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
