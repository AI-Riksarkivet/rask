"""`access/my-permissions` answers what the caller may do on an object, and takes no subject.

It asks a check of each relation for the caller alone, so it discloses nobody else's grants and needs no owner's gate.
"""

import asyncio
from collections.abc import Sequence
from typing import Any, cast

import pytest
from lance_namespace import UnauthenticatedError, UnsupportedOperationError
from openfga_sdk.api.open_fga_api import OpenFgaApi
from openfga_sdk.client import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.v1.endpoints import access
from lakehouse.governed import fga_provision, fga_reads
from tests.callers import person
from tests.catalog_settings import catalog_settings, governed_settings
from tests.unit.named_resolver import NamedResolver


#: A uuid no table or namespace has.
NO_OBJECT = "00000000-0000-4000-8000-000000000001"


def _run(*, fga_enabled: bool = True, token_present: bool = True) -> access.MyPermissionsResponse:
    """Drive `_my_permissions` on a namespace up to its refusal: neither case reaches OpenFGA."""
    client = cast("OpenFgaClient", object())
    settings = governed_settings() if fga_enabled else catalog_settings()
    token = person("alice") if token_present else None
    return asyncio.run(
        access._my_permissions(AuthzContext(client=client, settings=settings, token=token), resolver=NamedResolver(), fga_type="namespace", id="gold")
    )


@pytest.fixture
def batches_to_openfga(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, str, str]]]:
    """Every BatchCheck request the catalog sends OpenFGA, each as the `(user, relation, object)` items it asks."""
    sent: list[list[tuple[str, str, str]]] = []
    batch_check = OpenFgaApi.batch_check

    async def counted_batch_check(api: OpenFgaApi, body: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's untyped request and answer
        sent.append([(item.tuple_key.user, item.tuple_key.relation, item.tuple_key.object) for item in body.checks])
        return await batch_check(api, body, **kwargs)

    monkeypatch.setattr(OpenFgaApi, "batch_check", counted_batch_check)
    return sent


@pytest.mark.parametrize(
    ("kind", "door", "sight"),
    [
        pytest.param("table", "/management/v1/table/lance_catalog$db$t", "can_get_metadata", id="table"),
        pytest.param("namespace", "/management/v1/namespace/lance_catalog$db", "visible_from_above", id="namespace"),
        pytest.param("warehouse", "/management/v1/warehouse/lance_catalog", "visible_from_above", id="warehouse"),
        pytest.param("project", "/management/v1/projects/p1", "visible_from_above", id="project"),
        pytest.param("classification", "/management/v1/classification/pii", "can_get_metadata", id="classification"),
    ],
)
def test_every_action_is_answered_in_one_batch_as_a_check_of_each_answers_it(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    batches_to_openfga: list[list[tuple[str, str, str]]],
    kind: str,
    door: str,
    sight: str,
) -> None:
    """`sight` is what `can_get_metadata` is sent as: a check of it on a container could read everything inside."""
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    alice = catalog.person("alice")
    catalog.store.write((alice, "admin", "project:p1"), (alice, "reader", catalog.ESTATE), (alice, "curator", "classification:pii"))
    batches_to_openfga.clear()

    answer = catalog.ok(f"{door}/access/my-permissions", "alice", json={})

    obj, relations = answer["object"], access._can_relations(kind)
    assert batches_to_openfga == [[(alice, sight if relation == "can_get_metadata" else relation, obj) for relation in relations]]
    assert list(answer["permissions"]) == list(relations)
    assert answer["permissions"] == _one_check_each(catalog.store, alice, relations, obj)


def _one_check_each(store: Any, user: str, relations: Sequence[str], obj: str) -> dict[str, bool]:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """Whether `user` holds each of `relations` on `obj`, one Check for each."""

    async def ask() -> dict[str, bool]:
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client:
            return {relation: await fga_reads.check_fga_user(client, fga_user=user, relation=relation, obj=obj) for relation in relations}

    return asyncio.run(ask())


@pytest.mark.parametrize(
    ("caller", "granted", "allowed"),
    [
        pytest.param("alice", None, {"can_get_metadata": True, "can_create_table": True, "can_delete": True}, id="the-owner"),
        pytest.param("bob", "reader", {"can_get_metadata": True, "can_create_table": False, "can_delete": False}, id="a-reader"),
    ],
)
def test_reports_the_callers_own_verdicts(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    caller: str,
    granted: str | None,
    allowed: dict[str, bool],
) -> None:
    """On alice's namespace: alice as its creator, and bob as a reader."""
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    if granted is not None:
        door = "/management/v1/namespace/lance_catalog$db/access/grant"
        assert catalog.client.post(door, json={"user": f"dex~{caller}", "relation": granted}, headers=catalog.bearer("alice")).status_code == 200

    answered = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/my-permissions", json={}, headers=catalog.bearer(caller))

    assert answered.status_code == 200, answered.text
    assert {relation: answered.json()["permissions"][relation] for relation in allowed} == allowed


@pytest.fixture
def batches_and_lists(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[str]]:
    """The number of checks in each `batch_check` call, and the type each `list_objects` call lists."""
    batches: list[int] = []
    lists: list[str] = []
    batch_check, list_objects = OpenFgaClient.batch_check, OpenFgaClient.list_objects

    async def checking(client: OpenFgaClient, body: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's untyped request and answer
        batches.append(len(body.checks))
        return await batch_check(client, body, **kwargs)

    async def listing(client: OpenFgaClient, body: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's untyped request and answer
        lists.append(body.type)
        return await list_objects(client, body, **kwargs)

    monkeypatch.setattr(OpenFgaClient, "batch_check", checking)
    monkeypatch.setattr(OpenFgaClient, "list_objects", listing)
    return batches, lists


def _projects(count: int, *relations: str) -> list[dict[str, Any]]:
    return [{"kind": "project", "id": f"p{index}", "relations": list(relations)} for index in range(count)]


@pytest.mark.parametrize(
    ("items", "status", "asked_once"),
    [
        pytest.param(None, 200, (9, ["namespace", "project"]), id="objects-seen-unseen-and-absent"),
        pytest.param(_projects(500, "can_administer"), 200, (1000, ["project"]), id="a-thousand-pairs"),
        pytest.param([*_projects(499, "can_administer"), *_projects(1, "can_administer", "can_create_warehouse")], 400, None, id="one-pair-more-is-refused"),
        pytest.param(
            [{"kind": "table", "id": f"lance_catalog$db$t{index}", "relations": ["can_get_metadata"]} for index in range(101)],
            400,
            None,
            id="a-hundred-and-one-names-to-resolve-are-refused",
        ),
        pytest.param([{"kind": "project", "id": "p1", "uuid": NO_OBJECT}], 400, None, id="a-uuid-on-an-object-that-is-never-dropped-is-refused"),
    ],
)
def test_the_callers_permissions_on_many_objects_take_one_batch_and_one_list_of_each_kind_of_container_not_seen_from_above(  # noqa: PLR0913 — the catalog and the case
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    batches_and_lists: tuple[list[int], list[str]],
    items: list[dict[str, Any]] | None,
    status: int,
    asked_once: tuple[int, list[str]] | None,
) -> None:
    """Bob reads one namespace. An object they cannot see, one that does not exist and a project they see nothing in all answer
    false for every action, so the answer tells them nothing about what is there. A table they maintain and cannot see answers
    `can_maintain` false for the same reason, although the model grants it.

    At most a thousand (relation, object) pairs are asked, each object's visibility among them, and at most a hundred names,
    each of which is resolved through the store; one more is refused before anything is asked. `asked_once` is the checks of
    the one batch and the types of the lists after it.

    A uuid picks one of the objects that held a name, dropped or standing. Alice owns both here, bob may only see them, and
    mallory sees neither: they are answered about them as about a uuid nothing has, and so is everyone where the uuid is
    another name's."""
    catalog = governed_catalog
    for namespace in ("db", "hidden"):
        assert catalog.create_in_the_estate("alice", namespace).status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    catalog.create_table("alice", "lance_catalog$hidden$h")
    catalog.ok("/management/v1/namespace/lance_catalog$db/access/grant", "alice", json={"user": "dex~bob", "relation": "reader"})
    catalog.ok("/management/v1/table/lance_catalog$hidden$h/access/grant", "alice", json={"user": "dex~bob", "relation": "maintainer"})
    seen = [
        {"kind": "table", "id": "lance_catalog$db$t", "relations": ["can_get_metadata", "can_read_data", "can_drop"]},
        {"kind": "namespace", "id": "lance_catalog$hidden", "relations": ["can_get_metadata", "can_create_table"]},
        {"kind": "table", "id": "lance_catalog$hidden$h", "relations": ["can_maintain"]},
        {"kind": "table", "id": "lance_catalog$db$absent", "relations": ["can_get_metadata"]},
        {"kind": "project", "id": "p1", "relations": ["can_administer"]},
    ]
    batches, lists = batches_and_lists
    batches.clear()
    lists.clear()

    answered = catalog.client.post("/management/v1/access/my-permissions", json={"items": items or seen}, headers=catalog.bearer("bob"))

    if asked_once is None:
        assert (answered.status_code, answered.json().get("code"), batches, lists) == (status, 13, [], [])
        return
    assert answered.status_code == status, answered.text
    results = answered.json()["results"]
    checks, listed = asked_once
    assert (batches, sorted(lists)) == ([checks], listed)
    if items is not None:
        assert (len(results), any(any(result["permissions"].values()) for result in results)) == (500, False)
        return
    assert results == [
        {"kind": "table", "id": "lance_catalog$db$t", "uuid": None, "permissions": {"can_get_metadata": True, "can_read_data": True, "can_drop": False}},
        {"kind": "namespace", "id": "lance_catalog$hidden", "uuid": None, "permissions": {"can_get_metadata": False, "can_create_table": False}},
        {"kind": "table", "id": "lance_catalog$hidden$h", "uuid": None, "permissions": {"can_maintain": False}},
        {"kind": "table", "id": "lance_catalog$db$absent", "uuid": None, "permissions": {"can_get_metadata": False}},
        {"kind": "project", "id": "p1", "uuid": None, "permissions": {"can_administer": False}},
    ]

    twice = "lance_catalog$db$twice"
    catalog.create_table("alice", twice)
    dropped = catalog.uuid("table", twice, "alice")
    catalog.ok(f"/v1/table/{twice}/drop", "alice", json={})
    catalog.create_table("alice", twice)
    standing = catalog.uuid("table", twice, "alice")
    named = [(twice, dropped), (twice, standing), (twice, NO_OBJECT), ("lance_catalog$db$t", dropped)]
    asked = [{"kind": "table", "id": name, "uuid": uuid, "relations": ["can_get_metadata", "can_drop"]} for name, uuid in named]
    told = {caller: catalog.ok("/management/v1/access/my-permissions", caller, json={"items": asked})["results"] for caller in ("alice", "bob", "mallory")}

    assert [(answer["id"], answer["uuid"]) for answer in told["mallory"]] == named
    owned, only_seen, nothing = (
        {"can_get_metadata": True, "can_drop": True},
        {"can_get_metadata": True, "can_drop": False},
        {"can_get_metadata": False, "can_drop": False},
    )
    assert {caller: [answer["permissions"] for answer in answers] for caller, answers in told.items()} == {
        "alice": [owned, owned, nothing, nothing],
        "bob": [only_seen, only_seen, nothing, nothing],
        "mallory": [nothing] * 4,
    }


def test_no_token_is_refused_rather_than_answered_for_anonymous() -> None:
    """The caller is the subject of every check, so a fallback to "anonymous" would answer a different question."""
    with pytest.raises(UnauthenticatedError):
        _run(token_present=False)


def test_auth_off_stack_is_unsupported_not_all_true() -> None:
    """With authorization off there are no verdicts to report."""
    with pytest.raises(UnsupportedOperationError):
        _run(fga_enabled=False)
