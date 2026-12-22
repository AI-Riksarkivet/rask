"""A rung held until a time is not one held for good, wherever a door reads who holds what.

The estate's administrator boxes a rung in time at the raw tuple door. The grant doors write no end, so somebody holding a
rung for an hour could otherwise grant it to themselves for good.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest


ESTATE = "warehouse:lance_catalog"
NAMESPACE = "lance_catalog$db"
PROJECT = "acme"
ON_PROJECT = f"/management/v1/projects/{PROJECT}"
#: A box of an hour granted a minute ago, and one that ended a minute ago.
LIVE, EXPIRED = timedelta(minutes=1), timedelta(minutes=61)


@pytest.fixture
def estate(administered: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter double
    """root administers the estate, and alice made and owns `lance_catalog$db`."""
    catalog, _ = administered
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    return catalog


def _boxed(estate: Any, person: str, relation: str, obj: str, *, granted: timedelta) -> dict[str, Any]:  # noqa: ANN401 — the GovernedCatalog
    """Give `person` `relation` on `obj` for the hour that began `granted` ago, at the raw tuple door."""
    window = {"grant_time": (datetime.now(UTC) - granted).isoformat(), "grant_duration": "1h"}
    body = {"user": f"dex~{person}", "relation": relation, "object": obj, "condition": {"name": "non_expired_grant", "context": window}}
    return estate.ok("/management/v1/access/tuples", "root", json=body)


def _conditions(estate: Any, person: str, relation: str, obj: str) -> list[dict[str, Any] | None]:  # noqa: ANN401 — the GovernedCatalog
    """The condition of each tuple giving `person` `relation` on `obj`, as the tuple browser shows it."""
    read = estate.client.get("/management/v1/access/tuples", params={"object": obj}, headers=estate.bearer("root"))
    assert read.status_code == 200, read.text
    return [t.get("condition") for t in read.json()["tuples"] if (t["user"], t["relation"]) == (estate.person(person), relation)]


@pytest.mark.parametrize(
    ("authority", "to_bob"),
    [
        pytest.param("pass_grants", (403, 15), id="who-passes-on-what-she-holds"),
        pytest.param("manage_grants", (200, None), id="who-manages-every-grant"),
    ],
)
def test_a_holder_of_a_boxed_rung_never_gives_it_to_herself_for_good(estate: Any, authority: str, to_bob: tuple[int, int | None]) -> None:  # noqa: ANN401
    """judy is writer on the warehouse for an hour, reader for good, and holds a grant authority on the namespace. She may
    grant bob the writer rung only where she manages the namespace's grants."""
    namespace = f"namespace:{estate.uuid('namespace', NAMESPACE, 'alice')}"
    estate.store.write((estate.person("judy"), "reader", ESTATE), (estate.person("judy"), authority, namespace))
    _boxed(estate, "judy", "writer", ESTATE, granted=LIVE)
    before = estate.store.tuples()
    door, judy = f"/management/v1/namespace/{NAMESPACE}/access", estate.bearer("judy")

    seen = estate.ok(f"{door}/my-permissions", "judy")["permissions"]
    writer = [estate.client.post(f"{door}/grant", json={"user": f"dex~{who}", "relation": "writer"}, headers=judy) for who in ("judy", "bob")]
    reader = estate.client.post(f"{door}/grant", json={"user": "dex~bob", "relation": "reader"}, headers=judy)

    assert [(answer.status_code, answer.json().get("code")) for answer in writer] == [(403, 15), to_bob], [answer.text for answer in writer]
    assert reader.status_code == 200, reader.text
    bobs = {"reader", "writer"} if to_bob == (200, None) else {"reader"}
    assert estate.store.tuples() - before == {(estate.person("bob"), rung, namespace) for rung in bobs}
    assert (seen["can_create_table"], seen["can_grant_writer"], seen["can_grant_reader"]) == (True, "writer" in bobs, True)


@pytest.mark.parametrize("door", ["tuples", "simulate"])
@pytest.mark.parametrize(("parameter", "unreadable"), [("grant_time", "yesterday"), ("grant_duration", "1d")])
def test_a_box_openfga_cannot_read_is_the_callers_mistake(estate: Any, door: str, parameter: str, unreadable: str) -> None:  # noqa: ANN401
    """The answer names the parameter OpenFGA could not read, leaves out its value, and asks for no retry."""
    window = {"grant_time": "2026-01-01T00:00:00Z", "grant_duration": "1h"} | {parameter: unreadable}
    boxed = {"user": "dex~dave", "relation": "writer", "object": ESTATE, "condition": {"name": "non_expired_grant", "context": window}}
    asked = {"tuples": boxed, "simulate": {"user": "dex~dave", "relation": "writer", "object": ESTATE, "hypothetical": [boxed]}}
    before = estate.store.tuples()

    answer = estate.client.post(f"/management/v1/access/{door}", json=asked[door], headers=estate.bearer("root"))

    assert (answer.status_code, answer.json()["code"], "retry-after" in answer.headers) == (400, 13, False), answer.text
    assert [name for name in ("grant_time", "grant_duration", unreadable) if name in answer.json()["detail"]] == [parameter]
    assert estate.store.tuples() == before


@pytest.mark.parametrize("granted", [pytest.param(LIVE, id="a-live-box"), pytest.param(EXPIRED, id="an-expired-box")])
def test_a_grant_replaces_the_box_its_grantee_holds_the_rung_in(estate: Any, granted: timedelta) -> None:  # noqa: ANN401
    """alice grants dave the reader rung he holds for an hour, and he holds it for good. The administrator then boxes it again,
    which replaces that, and alice's revoke takes the boxed one away."""
    namespace, door = f"namespace:{estate.uuid('namespace', NAMESPACE, 'alice')}", f"/management/v1/namespace/{NAMESPACE}/access"
    _boxed(estate, "dave", "reader", namespace, granted=granted)
    dave = {"user": "dex~dave", "relation": "reader"}

    answer = estate.client.post(f"{door}/grant", json=dave, headers=estate.bearer("alice"))

    assert (answer.status_code, answer.json().get("changed")) == (200, True), answer.text
    assert _conditions(estate, "dave", "reader", namespace) == [None]
    boxed = _boxed(estate, "dave", "reader", namespace, granted=granted)
    assert _conditions(estate, "dave", "reader", namespace) == [boxed["condition"]]
    assert estate.ok(f"{door}/revoke", "alice", json=dave)["changed"] is True
    assert _conditions(estate, "dave", "reader", namespace) == []


def test_a_declared_grant_over_an_expired_box_gives_the_rung(estate: Any) -> None:  # noqa: ANN401
    """git declares a rung dave held until a time that has passed. The operator asks for a grant only when the declared-grants
    list says the rung is not held, so the list must not count one held in a box."""
    estate.store.write((estate.person("reconciler"), "operator", "estate:rask"))
    estate.ok("/management/v1/projects", "root", json={"id": PROJECT})
    operator, dave, project = estate.bearer("reconciler"), {"user": "dex~dave", "relation": "modifier"}, f"project:{PROJECT}"
    listed: list[list[tuple[str, bool]]] = []
    for _ in range(2):
        _boxed(estate, "dave", "modifier", project, granted=EXPIRED)
        declared = estate.client.get(f"{ON_PROJECT}/access/declared", headers=operator).json()["grants"]
        listed.append([(grant["relation"], grant["held"]) for grant in declared])

        answer = estate.ok(f"{ON_PROJECT}/access/grant", "reconciler", json=dave)

        assert (answer["granted"], answer["changed"]) == (True, True)
        assert _conditions(estate, "dave", "modifier", project) == [None]
    taken_back = estate.ok(f"{ON_PROJECT}/access/revoke", "reconciler", json=dave)

    assert listed == [[], [("modifier", False)]]
    assert (taken_back["changed"], _conditions(estate, "dave", "modifier", project)) == (True, [])
