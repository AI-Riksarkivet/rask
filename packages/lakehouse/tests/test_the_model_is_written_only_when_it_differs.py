"""When an upgrade writes the authorization model to OpenFGA, and when it leaves the stored one alone.

Every write adds a model to the store, so an unchanged one is not written. A change that is missed leaves the old rules in
force, and nothing reports it.
"""

import copy
from typing import Any

import pytest

from lakehouse.governed.auth.write_model import model_document, shape
from lakehouse.governed.fga_provision import ModelHistory, canonical_model


def needs_write(stored: dict[str, Any] | None, desired: dict[str, Any]) -> bool:
    """What the hook decides for a store that holds only `stored`."""
    return ModelHistory().read([] if stored is None else [stored], canonical_model(desired)).carrying is None


_READER: dict[str, Any] = {"computedUserset": {"relation": "reader"}}
_PASS_GRANTS: dict[str, Any] = {"computedUserset": {"relation": "pass_grants"}}
_READER_OR_PASS_GRANTS: dict[str, Any] = {"union": {"child": [_READER, _PASS_GRANTS]}}


def _model(**relations: list[str]) -> dict[str, Any]:
    """Types whose relations are all `define <name>: [user]`, in the form `fga model transform` writes.

    An empty relation body would hold no rule, and then two models could differ in their names alone.
    """
    return {
        "schema_version": "1.1",
        "type_definitions": [
            {
                "type": t,
                "relations": {name: {"this": {}} for name in names},
                "metadata": {"relations": {name: {"directly_related_user_types": [{"type": "user"}]} for name in names}},
            }
            for t, names in relations.items()
        ],
    }


def _warehouse(can_read_data: dict[str, Any], *, reader_types: list[dict[str, Any]] | None = None, condition: str = "") -> dict[str, Any]:
    """A `warehouse` type with two direct relations and one permission derived from them."""
    model = _model(warehouse=["reader", "pass_grants"])
    warehouse = model["type_definitions"][0]
    warehouse["relations"]["can_read_data"] = can_read_data
    if reader_types is not None:
        warehouse["metadata"]["relations"]["reader"]["directly_related_user_types"] = reader_types
    if condition:
        model["conditions"] = {"non_expired_grant": {"name": "non_expired_grant", "expression": condition}}
    return model


def _as_openfga_serves_it(model: dict[str, Any]) -> dict[str, Any]:
    """`model` as OpenFGA returns it: with an id of the server's and a default in each field that was left out."""
    served = copy.deepcopy(model)
    for definition in served["type_definitions"]:
        definition.setdefault("relations", {})
        metadata = definition.setdefault("metadata", None)
        if metadata is None:
            continue
        metadata.update(module="", source_info=None)
        for relation in metadata.get("relations", {}).values():
            relation.update(module="", source_info=None)
            for restriction in relation.get("directly_related_user_types", []):
                restriction.setdefault("condition", "")
    return {"id": "01STORED0000000000000000", **served}


def test_an_identical_model_is_not_rewritten() -> None:
    stored = _model(warehouse=["owner", "reader"])
    assert not needs_write(stored, _model(warehouse=["reader", "owner"])), "relation ORDER made two identical models look different"


def test_a_missing_relation_on_an_existing_type_is_a_difference() -> None:
    stored = _model(warehouse=["owner", "reader"])
    assert needs_write(stored, _model(warehouse=["owner", "reader", "maintainer"]))


@pytest.mark.parametrize(
    ("stored", "desired"),
    [
        pytest.param(_warehouse(_READER), _warehouse(_READER_OR_PASS_GRANTS), id="a-rewrite-WIDENED"),
        pytest.param(
            _warehouse(_READER),
            _warehouse(_READER, reader_types=[{"type": "user"}, {"type": "team", "relation": "member"}]),
            id="a-direct-TYPE-RESTRICTION-changed",
        ),
        pytest.param(
            _warehouse(_READER, condition="current_time < grant_time + grant_duration"),
            _warehouse(_READER, condition="current_time <= grant_time + grant_duration"),
            id="a-CONDITION-expression-changed",
        ),
    ],
)
def test_a_changed_rule_under_an_unchanged_name_is_a_difference(stored: dict[str, Any], desired: dict[str, Any]) -> None:
    """A `can_read_data` that was tightened in git and not written goes on granting what git no longer allows."""
    assert shape(stored) == shape(desired), "the premise: no type or relation NAME differs, only a rule"
    assert needs_write(stored, desired), "a rule edit under an unchanged relation name was reported as already written"


def test_the_shipped_model_as_the_store_serves_it_is_not_rewritten() -> None:
    """The id and the defaults that OpenFGA adds are no difference, or each upgrade would write one more model."""
    assert not needs_write(_as_openfga_serves_it(model_document()), model_document())


def test_the_shipped_model_with_one_rule_tightened_is_a_write() -> None:
    """The tightened model keeps only the first branch of the first union in the shipped one."""
    shipped = model_document()
    tightened = copy.deepcopy(shipped)
    type_name, relation, union = next(
        (definition["type"], name, body["union"])
        for definition in tightened["type_definitions"]
        for name, body in (definition.get("relations") or {}).items()
        if "union" in body
    )
    definition = next(d for d in tightened["type_definitions"] if d["type"] == type_name)
    definition["relations"][relation] = union["child"][0]

    assert shape(tightened) == shape(shipped), "the premise: no type or relation NAME differs, only a rule"
    assert needs_write(_as_openfga_serves_it(shipped), tightened), f"tightening {type_name}#{relation} was reported as already written"
