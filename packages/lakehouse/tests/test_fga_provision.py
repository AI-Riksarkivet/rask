"""The catalog finds the estate's OpenFGA store when it starts, and writes its model only when the store lacks it.

OpenFGA makes a new version of every model written and fills in defaults, so what it hands back is compared without them.
"""

import logging
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any, ClassVar

import pytest
from openfga_sdk import CreateStoreRequest, OpenFgaClient
from openfga_sdk.models import CreateStoreResponse, ListStoresResponse, ReadAuthorizationModelsResponse, WriteAuthorizationModelResponse

from lakehouse.governed import fga_model, fga_provision
from lakehouse.process.own_threads import ThreadSet
from tests.fga_answers import answer


MODEL: dict[str, Any] = {
    "schema_version": "1.1",
    "type_definitions": [
        {"type": "user"},
        {
            "type": "role",
            "relations": {"assignee": {"this": {}}},
            "metadata": {"relations": {"assignee": {"directly_related_user_types": [{"type": "user"}, {"relation": "assignee", "type": "role"}]}}},
        },
    ],
    "conditions": {},
}


def _as_openfga_stores_it(model: dict[str, Any]) -> dict[str, Any]:
    """`model` with the defaults OpenFGA fills in."""
    types: list[dict[str, Any]] = []
    for definition in model["type_definitions"]:
        stored: dict[str, Any] = {"type": definition["type"], "relations": definition.get("relations") or {}, "metadata": None}
        metadata = definition.get("metadata")
        if metadata:
            relations = {
                name: {
                    "directly_related_user_types": [{"condition": "", **entry} for entry in body.get("directly_related_user_types", [])],
                    "module": "",
                    "source_info": None,
                }
                for name, body in metadata["relations"].items()
            }
            stored["metadata"] = {"module": "", "relations": relations, "source_info": None}
        types.append(stored)
    return {"schema_version": model["schema_version"], "type_definitions": types, "conditions": model.get("conditions") or {}}


def _stored_model(model: dict[str, Any]) -> dict[str, Any]:
    """The store's model as `ReadAuthorizationModels` lists it: the body as OpenFGA stores it, under its id."""
    return {"id": "model-EXISTING", **_as_openfga_stores_it(model)}


#: The estate's store, as `ListStores` lists it.
_ESTATE_STORE = {"id": "store-1", "name": "lance-catalog", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}


class _ModelStoreClient:
    requests: ClassVar[list[Any]] = []
    current: ClassVar[Any] = None
    reads: ClassVar[int] = 0
    empty_store: ClassVar[bool] = False

    def __init__(self, configuration: Any) -> None:
        self._config = configuration

    async def __aenter__(self) -> _ModelStoreClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def list_stores(self, options: dict[str, Any] | None = None) -> Any:
        stores = [] if _ModelStoreClient.empty_store else [_ESTATE_STORE]
        return answer({"stores": stores, "continuation_token": ""}, ListStoresResponse)

    async def create_store(self, _request: Any) -> Any:
        return answer({**_ESTATE_STORE, "id": "store-NEW"}, CreateStoreResponse)

    async def read_authorization_models(self, options: dict[str, Any] | None = None) -> Any:
        del options
        _ModelStoreClient.reads += 1
        held = [_ModelStoreClient.current] if _ModelStoreClient.current is not None else []
        return answer({"authorization_models": held, "continuation_token": ""}, ReadAuthorizationModelsResponse)

    async def write_authorization_model(self, request: Any) -> Any:
        _ModelStoreClient.requests.append(request)
        return answer({"authorization_model_id": "model-NEWLY-WRITTEN"}, WriteAuthorizationModelResponse)


def _install(monkeypatch: pytest.MonkeyPatch, *, desired: dict[str, Any], stored: dict[str, Any] | None, empty_store: bool = False) -> None:
    _ModelStoreClient.requests = []
    _ModelStoreClient.reads = 0
    _ModelStoreClient.empty_store = empty_store
    _ModelStoreClient.current = _stored_model(stored) if stored is not None else None
    monkeypatch.setattr(fga_provision, "OpenFgaClient", _ModelStoreClient)
    monkeypatch.setattr(fga_model, "load_model", lambda: desired)


def _with_wildcard_assignee(model: dict[str, Any]) -> dict[str, Any]:
    """`model` with `role#assignee`'s `[user]` widened to `[user:*]`, so only the `wildcard: {}` marker differs."""
    role = {**model["type_definitions"][1]}
    role["metadata"] = {
        "relations": {"assignee": {"directly_related_user_types": [{"type": "user", "wildcard": {}}, {"relation": "assignee", "type": "role"}]}}
    }
    return {**model, "type_definitions": [model["type_definitions"][0], role]}


@pytest.mark.asyncio
async def test_a_wildcard_only_write_names_the_relation_it_changed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, own_threads: ThreadSet
) -> None:
    """An operator reads the log's `changed` to learn what a new model version is about."""
    _install(monkeypatch, desired=_with_wildcard_assignee(MODEL), stored=MODEL)

    with caplog.at_level(logging.INFO, logger=fga_provision.__name__):
        await fga_provision.provision("http://fga:8080", threads=own_threads, token_file=None, store_work=nullcontext)

    [written] = [record for record in caplog.records if record.getMessage() == "openfga_model_written"]
    assert written.__dict__["changed"] == ["role#assignee"], "the write was logged without the relation whose restriction it changed"


@pytest.mark.parametrize("name", ["this"])
def test_a_relation_named_like_an_empty_message_is_not_kept_as_one(name: str) -> None:
    """An empty `this` or `wildcard` means something in a rule. Under a relation of that name it is only a filled default."""
    authored: dict[str, Any] = {
        "schema_version": "1.1",
        "type_definitions": [
            {"type": "user"},
            {
                "type": "doc",
                "relations": {"owner": {"this": {}}, name: {"computedUserset": {"relation": "owner"}}},
                "metadata": {"relations": {"owner": {"directly_related_user_types": [{"type": "user"}]}}},
            },
        ],
    }
    served = _as_openfga_stores_it(authored)
    served["type_definitions"][1]["metadata"]["relations"][name] = {"directly_related_user_types": [], "module": "", "source_info": None}

    assert fga_provision.canonical_model(served) == fga_provision.canonical_model(authored), f"the empty metadata fill under a relation named {name!r} was kept"


@pytest.mark.asyncio
async def test_an_unchanged_model_is_not_rewritten(monkeypatch: pytest.MonkeyPatch, own_threads: ThreadSet) -> None:
    _install(monkeypatch, desired=MODEL, stored=MODEL)

    store_id, model_id = await fga_provision.provision("http://fga:8080", threads=own_threads, token_file=None, store_work=nullcontext)

    assert _ModelStoreClient.requests == [], "an unchanged model must not mint a new version on every pod start"
    assert (store_id, model_id) == ("store-1", "model-EXISTING"), "the estate keeps answering with the model it already has"


@pytest.mark.asyncio
async def test_a_brand_new_store_is_modelled_without_a_read(monkeypatch: pytest.MonkeyPatch, own_threads: ThreadSet) -> None:
    _install(monkeypatch, desired=MODEL, stored=None, empty_store=True)

    store_id, model_id = await fga_provision.provision("http://fga:8080", threads=own_threads, token_file=None, store_work=nullcontext)

    assert _ModelStoreClient.reads == 0, "a first boot must not depend on a model that cannot exist yet"
    assert len(_ModelStoreClient.requests) == 1
    assert (store_id, model_id) == ("store-NEW", "model-NEWLY-WRITTEN")


def test_the_canonical_form_matches_a_real_sdk_model_not_just_a_double() -> None:
    """The SDK's `to_dict()` says `computed_userset` where `model.json` says `computedUserset`, unless asked to serialize.

    Compared so, no model would ever read as unchanged. A dict standing in for the SDK's objects would hide it.
    """
    from openfga_sdk.models.object_relation import ObjectRelation
    from openfga_sdk.models.type_definition import TypeDefinition
    from openfga_sdk.models.userset import Userset

    authored = {
        "schema_version": "1.1",
        "type_definitions": [
            {"type": "user"},
            {"type": "doc", "relations": {"can_read": {"computedUserset": {"relation": "owner"}}}},
        ],
        "conditions": {},
    }

    class _Stored:
        id = "model-EXISTING"
        schema_version = "1.1"
        conditions: ClassVar[dict[str, Any]] = {}
        type_definitions: ClassVar[list[Any]] = [
            TypeDefinition(type="user"),
            TypeDefinition(type="doc", relations={"can_read": Userset(computed_userset=ObjectRelation(relation="owner"))}),
        ]

    assert fga_provision.canonical_model(_Stored()) == fga_provision.canonical_model(authored), (
        "the stored model and the authored one must canonicalise equal, or the unchanged-model skip is a "
        "branch that never runs and every boot mints another version"
    )


def _sdk_assignee_model(*, wildcard: bool) -> Any:
    """`role#assignee: [user]` or `[user:*]` as SDK objects, whose `wildcard` is `{}` or `None`."""
    from openfga_sdk.models.metadata import Metadata
    from openfga_sdk.models.relation_metadata import RelationMetadata
    from openfga_sdk.models.relation_reference import RelationReference
    from openfga_sdk.models.type_definition import TypeDefinition
    from openfga_sdk.models.userset import Userset

    restriction = RelationReference(type="user", wildcard={} if wildcard else None, condition="")
    role = TypeDefinition(
        type="role",
        relations={"assignee": Userset(this={})},
        metadata=Metadata(relations={"assignee": RelationMetadata(directly_related_user_types=[restriction], module="")}, module=""),
    )

    class _Stored:
        id = "model-EXISTING"
        schema_version = "1.1"
        conditions: ClassVar[dict[str, Any]] = {}
        type_definitions: ClassVar[list[Any]] = [TypeDefinition(type="user"), role]

    return _Stored()


def _authored_assignee_model(*, wildcard: bool) -> dict[str, Any]:
    restriction: dict[str, Any] = {"type": "user", "wildcard": {}} if wildcard else {"type": "user"}
    return {
        "schema_version": "1.1",
        "type_definitions": [
            {"type": "user"},
            {"type": "role", "relations": {"assignee": {"this": {}}}, "metadata": {"relations": {"assignee": {"directly_related_user_types": [restriction]}}}},
        ],
        "conditions": {},
    }


@pytest.mark.parametrize(("stored", "desired"), [(True, False), (False, True)], ids=["sdk-[user:*]-repo-[user]", "sdk-[user]-repo-[user:*]"])
def test_a_wildcard_toggle_survives_the_canonical_form_of_a_real_sdk_model(stored: bool, desired: bool) -> None:
    """If every empty dict were dropped the two would compare equal, and the store's rule would stay in force."""
    assert fga_provision.canonical_model(_sdk_assignee_model(wildcard=stored)) != fga_provision.canonical_model(_authored_assignee_model(wildcard=desired))


def _schema_fields(matches: Callable[[str], bool]) -> set[str]:
    """Wire names of every field in the SDK's authorization-model schema whose declared type `matches`."""
    import re

    from openfga_sdk import models

    found: set[str] = set()
    seen: set[str] = set()
    pending = ["AuthorizationModel"]
    while pending:
        klass = getattr(models, pending.pop())
        for attr, kind in (getattr(klass, "openapi_types", None) or {}).items():
            if matches(kind):
                found.add(klass.attribute_map[attr])
            inner = re.sub(r"^(?:list\[|dict\[str, )(.*)\]$", r"\1", kind)
            if hasattr(models, inner) and inner not in seen:
                seen.add(inner)
                pending.append(inner)
    return found


def _empty_message_fields() -> set[str]:
    """Every field the schema types as an empty message (`object`)."""
    return _schema_fields(lambda kind: kind == "object")


def test_every_empty_message_in_the_model_schema_survives_the_canonical_form() -> None:
    """An empty message has a meaning by being there: `this` is a direct assignment and `wildcard` is `[x:*]`.

    The fields come from the SDK's schema, so one that a later SDK adds is covered.
    """
    fields = _empty_message_fields()
    assert {"this", "wildcard"} <= fields, f"the schema walk lost a known empty message: {sorted(fields)}"

    bare = fga_provision.canonical_model({"schema_version": "1.1", "type_definitions": [{"type": "t"}]})
    dropped = [f for f in sorted(fields) if fga_provision.canonical_model({"schema_version": "1.1", "type_definitions": [{"type": "t", f: {}}]}) == bare]
    assert not dropped, f"the canonical form strips these empty messages, so a model differing only by them reads as unchanged: {dropped}"


@pytest.mark.parametrize("wildcard", [True, False], ids=["[user:*]", "[user]"])
def test_an_unchanged_restriction_in_a_real_sdk_model_is_still_unchanged(wildcard: bool) -> None:
    """The SDK gives an absent wildcard as `None` and an absent `condition` or `module` as `""`."""
    assert fga_provision.canonical_model(_sdk_assignee_model(wildcard=wildcard)) == fga_provision.canonical_model(_authored_assignee_model(wildcard=wildcard))


@pytest.mark.asyncio
async def test_the_estates_store_is_found_behind_more_stores_than_one_listing_page_holds(openfga: Any, own_threads: ThreadSet) -> None:
    """OpenFGA lists 50 stores a page, oldest first. A catalog that read one page would create a second store and lose every
    grant held in the first."""
    async with OpenFgaClient(fga_provision.client_configuration(openfga.url, token_file=None)) as client:
        for index in range(60):
            await client.create_store(CreateStoreRequest(name=f"other-{uuid.uuid4().hex}-{index}"))
    name = f"estate-{uuid.uuid4().hex}"
    first, _ = await fga_provision.provision(openfga.url, threads=own_threads, token_file=None, store_work=nullcontext, store_name=name)

    again, _ = await fga_provision.provision(openfga.url, threads=own_threads, token_file=None, store_work=nullcontext, store_name=name)
    resolved, _ = await fga_provision.resolve(openfga.url, threads=own_threads, token_file=None, store_name=name, deadline_seconds=5, poll_seconds=0.1)

    assert (again, resolved) == (first, first)
