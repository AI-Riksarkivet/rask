"""Once a governed object is dropped through its door, no tuple in the store names it, as its object or as its user.

A tuple left naming a dropped object is a stale grant: an object later made under the same id inherits it. A revoke
reads an object's tuples BY OBJECT, so a tuple in which the dropped object stands in the USER position is one that
read cannot see, and each such shape needs its own answer on delete (the inverse ``child`` edge a revoke rebuilds from
the ``parent`` edge, a project's delete ending its roles, a warehouse's delete taking its project edge).

The shapes are read off the authorization model the catalog loads, so a shape the model gains is held to the property
the day it lands: a tuple of every shape is on the store before the drops, written by the doors where they write one
and seeded straight to the store where none does. A shape over a type this test builds no instance of fails it until
the type is built and dropped here or named in :data:`NOT_DROPPED` with the reason no door drops it.

On the catalog as deployed with authorization on, a real OpenFGA deciding on a store of the test's own: root
administers the estate, makes the project ``acme``, its warehouse on a bucket of its own, a namespace, a namespace in
it, a table in that, and a role of the project, each through its door, then drops them leaf first through theirs. A
tuple naming a child is swept by its parent's own revoke when the parent is dropped too, so a namespace in the estate's
own warehouse, which no door drops, stands for every child whose parent outlives it: the inverse ``child`` edge naming
it goes only by its own drop.
"""

from typing import Any

from lakehouse.governed import fga_model
from tests.governed_catalog import GovernedCatalog


ROOT = "root"
PROJECT, WAREHOUSE = "acme", "acme-wh"
OUTER, INNER = f"{WAREHOUSE}$raw", f"{WAREHOUSE}$raw$inner"
TABLE = f"{INNER}$t"
#: A namespace in the estate's own warehouse, whose parent outlives it.
LOOSE = "loose"

#: The types that stand in an object-as-user shape and that no door makes or drops, each with the reason.
NOT_DROPPED: dict[str, str] = {
    "estate": "the one estate object, declared by the release; no door makes or drops it",
    "revision": "a project's admin revision is bookkeeping with no relations; a project's delete takes its tuple with the project's",
    "tuple_migration": "a record of a tuple migration the store has run, on the estate root alone; no door makes or drops one",
    "classification": "a label is a name a tuple carries, curated at the estate's tuple door; no door makes or drops one",
    "materialized_view": "the dir backend answers every create 406 Unsupported, so no door makes one",
}


def _object_as_user_shapes() -> set[tuple[str, str, str]]:
    """Each ``(object type, relation, user type)`` the model admits with a governed object, not a person, as the user.

    A ``relation``-qualified entry (``role#assignee``) is a userset and a ``wildcard`` one a public grant: neither puts
    an object in the user position.
    """
    model = fga_model.load_model()
    governed = {definition["type"] for definition in model["type_definitions"]} - {"user"}
    return {
        (definition["type"], relation, str(direct["type"]))
        for definition in model["type_definitions"]
        for relation, info in ((definition.get("metadata") or {}).get("relations") or {}).items()
        for direct in info.get("directly_related_user_types") or []
        if direct.get("type") in governed and "relation" not in direct and "wildcard" not in direct
    }


def _ok(catalog: GovernedCatalog, method: str, path: str, status: int = 200, **kwargs: Any) -> Any:  # noqa: ANN401 — the request's keywords and the door's JSON
    answer = catalog.client.request(method, path, headers=catalog.bearer(ROOT), **kwargs)
    assert answer.status_code == status, f"{method} {path}: {answer.status_code} {answer.text}"
    return answer.json()


def _built(catalog: GovernedCatalog) -> dict[str, list[str]]:
    """The estate made through the doors, as the FGA objects each type's instances are governed as."""
    _ok(catalog, "POST", "/management/v1/projects", json={"id": PROJECT})
    _ok(catalog, "POST", "/management/v1/warehouses", json={"id": WAREHOUSE, "project": PROJECT, "bucket": f"{WAREHOUSE}-bucket"})
    for namespace in (OUTER, INNER):
        _ok(catalog, "POST", f"/v1/namespace/{namespace}/create", json={})
    catalog.create_table(ROOT, TABLE)
    loose = catalog.create_in_the_estate(ROOT, LOOSE)
    assert loose.status_code == 200, loose.text
    role = _ok(catalog, "POST", f"/management/v1/projects/{PROJECT}/roles", 201, json={"name": "analysts"})
    return {
        "project": [f"project:{PROJECT}"],
        "warehouse": [f"warehouse:{WAREHOUSE}"],
        "namespace": [f"namespace:{catalog.uuid('namespace', name, ROOT)}" for name in (OUTER, INNER, f"lance_catalog${LOOSE}")],
        "table": [f"table:{catalog.uuid('table', TABLE, ROOT)}"],
        "role": [f"role:{role['id']}"],
    }


def _seed_every_shape(catalog: GovernedCatalog, shapes: set[tuple[str, str, str]], built: dict[str, list[str]]) -> None:
    """Write a tuple of each of ``shapes`` no door wrote, between instances ``built`` holds."""
    held = {(obj.partition(":")[0], relation, user.partition(":")[0]) for user, relation, obj in catalog.store.tuples() if "#" not in user}
    for object_type, relation, user_type in sorted(shapes - held):
        if object_type in NOT_DROPPED or user_type in NOT_DROPPED:
            continue
        obj = built[object_type][0]
        user = next(candidate for candidate in built[user_type] if candidate != obj)
        catalog.store.write((user, relation, obj))


def test_no_tuple_names_an_object_once_its_door_dropped_it(governed_catalog: GovernedCatalog) -> None:
    catalog = governed_catalog
    catalog.store.write((catalog.person(ROOT), "admin", "estate:rask"))
    shapes = _object_as_user_shapes()
    built = _built(catalog)
    shape_types = {each for object_type, _, user_type in shapes for each in (object_type, user_type)}
    assert shape_types - set(built) == set(NOT_DROPPED), "a type in an object-as-user shape is neither built and dropped here nor named in NOT_DROPPED"
    _seed_every_shape(catalog, shapes, built)
    dropped = [obj for instances in built.values() for obj in instances]
    assert set(catalog.naming(dropped)) == set(dropped), "an object was named by no tuple, so its drop would pass vacuously"

    _ok(catalog, "POST", f"/v1/table/{TABLE}/drop", json={})
    for namespace in (f"lance_catalog${LOOSE}", INNER, OUTER):
        _ok(catalog, "POST", f"/v1/namespace/{namespace}/drop", json={})
    _ok(catalog, "DELETE", f"/management/v1/warehouses/{WAREHOUSE}", params={"purge_bucket": "true"})
    _ok(catalog, "DELETE", f"/management/v1/projects/{PROJECT}")

    left = {obj: {held for held in catalog.store.tuples() if obj in (held[0].partition("#")[0], held[2])} for obj in dropped}
    assert {obj: tuples for obj, tuples in left.items() if tuples} == {}
