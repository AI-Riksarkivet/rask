"""The authorization model this image carries, as data, and the hierarchy's two-way edge. Nothing here dials OpenFGA.

`auth/model.fga` is the source and `auth/model.json` its compiled form.
"""

import functools
import json
from pathlib import Path
from typing import Any, Final, Literal

from openfga_sdk.client.models import ClientTuple


_MODEL_PATH = Path(__file__).resolve().parent / "auth" / "model.json"
_MODEL_DSL_PATH = _MODEL_PATH.with_name("model.fga")


# The types that declare a `child` relation. Adding `child` to a type in `model.fga` means adding the type here too.
CHILD_EDGE_PARENT_TYPES: Final = frozenset({"project", "warehouse", "namespace"})


def container_relation(obj: str) -> Literal["parent", "project"]:
    """The relation through which `obj` names its container: `project` on a warehouse, `parent` on every other type.

    A role names its project by `project` too, but a role is not contained: nothing granted on it shows the project.
    """
    return "project" if obj.startswith("warehouse:") else "parent"


def hierarchy_edge_tuples(*, child_object: str, parent_object: str) -> list[ClientTuple]:
    """Both directions of one parent-child link, the one on the child first. Always write a link through this.

    OpenFGA cannot follow a tuple backwards. With the edge on the child alone, someone who may read a table cannot see
    the namespace, warehouse and project that hold it.
    """
    tuples = [ClientTuple(user=parent_object, relation=container_relation(child_object), object=child_object)]
    if parent_object.split(":", 1)[0] in CHILD_EDGE_PARENT_TYPES:
        tuples.append(ClientTuple(user=child_object, relation="child", object=parent_object))
    return tuples


@functools.cache
def load_model() -> dict[str, Any]:
    """The compiled model, read once per process. Every caller shares the one value, so do not change it."""
    return json.loads(_MODEL_PATH.read_text())


@functools.cache
def model_types() -> frozenset[str]:
    """The object types the model defines."""
    return frozenset(str(definition["type"]) for definition in load_model()["type_definitions"])


@functools.cache
def _type_restrictions(fga_type: str) -> dict[str, frozenset[str]]:
    """Each relation on `fga_type` and the subjects its tuples may name, as `type_restrictions` answers them."""
    definition = next((d for d in load_model()["type_definitions"] if d["type"] == fga_type), {})
    relations = (definition.get("metadata") or {}).get("relations") or {}
    return {relation: frozenset(map(_restriction, meta.get("directly_related_user_types") or ())) for relation, meta in relations.items()}


def _restriction(entry: dict[str, Any]) -> str:
    """One type restriction of the model's JSON, written as its DSL writes it."""
    if entry.get("relation"):
        form = f"{entry['type']}#{entry['relation']}"
    elif "wildcard" in entry:
        form = f"{entry['type']}:*"
    else:
        form = str(entry["type"])
    return f"{form} with {entry['condition']}" if entry.get("condition") else form


def type_restrictions(fga_type: str, relation: str) -> frozenset[str]:
    """The subjects a tuple of `relation` on `fga_type` may name, as the model's DSL writes them.

    For example `user`, `user:*`, `role#assignee` or `user with non_expired_grant`. Empty for a computed relation, and for
    one the model does not define there.
    """
    return _type_restrictions(fga_type).get(relation, frozenset())


@functools.cache
def defines(fga_type: str, relation: str) -> bool:
    """Whether the model defines `relation` on `fga_type`, a computed relation included."""
    definition = next((d for d in load_model()["type_definitions"] if d["type"] == fga_type), {})
    return relation in (definition.get("relations") or {})


def admits(fga_type: str, relation: str, user: str, *, condition: str | None = None) -> bool:
    """Whether a tuple of `relation` on `fga_type` may name `user`, as the store judges it.

    A relation may take a subject only with a condition, or only without one, so a tuple's `condition` is part of the
    question.
    """
    head, _, userset = user.partition("#")
    user_type, _, user_id = head.partition(":")
    met = f"{user_type}#{userset}" if userset else f"{user_type}:*" if user_id == "*" else user_type
    return (f"{met} with {condition}" if condition else met) in type_restrictions(fga_type, relation)


def machine_relations(fga_type: str) -> frozenset[str]:
    """The relations on `fga_type` that only a single user can hold (`[user]`): the model's roles for machines.

    No role assignment, wildcard or condition confers one, so each grant names one account.
    """
    return frozenset(relation for relation, restrictions in _type_restrictions(fga_type).items() if restrictions == {"user"})


def load_model_dsl() -> str:
    """The text of `model.fga`."""
    return _MODEL_DSL_PATH.read_text()


__all__ = [
    "CHILD_EDGE_PARENT_TYPES",
    "admits",
    "hierarchy_edge_tuples",
    "load_model",
    "load_model_dsl",
    "machine_relations",
    "model_types",
    "type_restrictions",
]
