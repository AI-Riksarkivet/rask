"""The permission SELF-view — ``POST /v1/{table,namespace}/{id}/access/my-permissions``.

Three properties, and each exists because its opposite was the reason no such surface shipped before:

1. It answers with a Check of each relation for the caller, all in one BatchCheck — never ``list_users``. The sibling
   ``access/list`` enumerates who holds what, which discloses principals and is why that route clears
   the owner bar. "What may I do here" describes only the person asking.
2. It takes NO subject. A self-view that accepts a ``user`` is the enumeration question renamed, and
   would need the owner gate back.
3. The subject is the caller's principal, turned into its OpenFGA user once (``fga_ids.user_object``); a
   user id that matches no tuple makes every relation answer a correct-looking ``false``, and the page
   renders "you may do nothing" for an owner.

Sync via ``asyncio.run`` — no async-plugin dependency (this repo does not set ``asyncio_mode``).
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
    """Every BatchCheck request the catalog sends OpenFGA, each as the ``(user, relation, object)`` items it asks."""
    sent: list[list[tuple[str, str, str]]] = []
    batch_check = OpenFgaApi.batch_check

    async def counted_batch_check(api: OpenFgaApi, body: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the SDK's untyped request and answer
        sent.append([(item.tuple_key.user, item.tuple_key.relation, item.tuple_key.object) for item in body.checks])
        return await batch_check(api, body, **kwargs)

    monkeypatch.setattr(OpenFgaApi, "batch_check", counted_batch_check)
    return sent


@pytest.mark.parametrize(
    ("kind", "door"),
    [
        pytest.param("table", "/management/v1/table/lance_catalog$db$t", id="table"),
        pytest.param("namespace", "/management/v1/namespace/lance_catalog$db", id="namespace"),
        pytest.param("warehouse", "/management/v1/warehouse/lance_catalog", id="warehouse"),
        pytest.param("project", "/management/v1/projects/p1", id="project"),
        pytest.param("classification", "/management/v1/classification/pii", id="classification"),
    ],
)
def test_every_action_is_answered_in_one_batch_as_a_check_of_each_answers_it(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    batches_to_openfga: list[list[tuple[str, str, str]]],
    kind: str,
    door: str,
) -> None:
    """Each ``can_*`` the model defines on the kind is answered for the caller as one Check of it answers, every one in a
    single BatchCheck request."""
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    alice = catalog.person("alice")
    catalog.store.write((alice, "admin", "project:p1"), (alice, "reader", catalog.ESTATE), (alice, "curator", "classification:pii"))
    batches_to_openfga.clear()

    answer = catalog.ok(f"{door}/access/my-permissions", "alice", json={})

    obj, relations = answer["object"], access._can_relations(kind)
    assert batches_to_openfga == [[(alice, relation, obj) for relation in relations]]
    assert list(answer["permissions"]) == list(relations)
    assert answer["permissions"] == _one_check_each(catalog.store, alice, relations, obj)


def _one_check_each(store: Any, user: str, relations: Sequence[str], obj: str) -> dict[str, bool]:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """``user``'s verdict on each of ``relations`` on ``obj``, one Check apiece."""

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
    """Each caller is answered the real model's verdict for themself, on alice's namespace: her own as its creator, and a
    reader's."""
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    if granted is not None:
        door = "/management/v1/namespace/lance_catalog$db/access/grant"
        assert catalog.client.post(door, json={"user": f"dex~{caller}", "relation": granted}, headers=catalog.bearer("alice")).status_code == 200

    answered = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/my-permissions", json={}, headers=catalog.bearer(caller))

    assert answered.status_code == 200, answered.text
    assert {relation: answered.json()["permissions"][relation] for relation in allowed} == allowed


def test_no_token_is_refused_rather_than_answered_for_anonymous() -> None:
    """The siblings fall back to "anonymous" for their AUDIT row; here the subject IS the subject of
    every Check, so an anonymous fallback would silently answer a different question."""
    with pytest.raises(UnauthenticatedError):
        _run(token_present=False)


def test_auth_off_stack_is_unsupported_not_all_true() -> None:
    """With FGA off there are no verdicts to report. Answering all-true would make a dev stack teach
    the UI the wrong shape; answering all-false would hide every control from everyone."""
    with pytest.raises(UnsupportedOperationError):
        _run(fga_enabled=False)
