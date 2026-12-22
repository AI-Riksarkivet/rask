"""The estate admin's tuple browser, `GET /management/v1/access/tuples`.

OpenFGA's Read takes a filter only with an object type and, beside it, an object id or a user. The door refuses any other
filter itself, because a refusal by OpenFGA would be answered as an outage. Tuples hold a table or namespace by uuid, so
the browser answers its current name beside it.
"""

from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest

from lakehouse.governed import fga_ids
from lakehouse.governed.auth import tuple_migrations
from tests.governed_catalog import FORMER_LINEAGE_USER


TUPLES = "/management/v1/access/tuples"
#: The Lance Namespace spec's code for a refused input.
INVALID_INPUT = 13
PROBLEM = "application/problem+json"

ROOT_OWNS_THE_ESTATE = (fga_ids.user_object("dex~root"), "owner", "estate:rask")
ALICE_CURATES_PII = (fga_ids.user_object("dex~alice"), "curator", "classification:pii")
BOB_APPLIES_PII = (fga_ids.user_object("dex~bob"), "apply", "classification:pii")
ALICE_APPLIES_RESTRICTED = (fga_ids.user_object("dex~alice"), "apply", "classification:restricted")
STEWARDS_APPLY_RESTRICTED = ("role:stewards#assignee", "apply", "classification:restricted")
#: The `decider` of the release's former lineage service. The catalog's boot takes it from that account.
LINEAGE_DECIDES = (FORMER_LINEAGE_USER, "decider", "estate:rask")
#: The record of each tuple migration the catalog's boot ran on the store it found new.
MIGRATIONS_RUN = {(f"tuple_migration:{m.id}", "tuple_migration", "estate:rask") for m in tuple_migrations.MIGRATIONS}

TYPE_ALONE = (
    "a type-only filter is not supported: OpenFGA's Read API needs an object id or a user beside an object type — "
    "add user= (that subject's tuples of this type) or object= (one object's tuples)"
)
USER_ALONE = (
    "a user-only filter is not supported: OpenFGA's Read API requires an object type whenever a tuple filter is sent — "
    "add object_type= (that subject's tuples of one type) or object= (one object's tuples)"
)
NOT_A_TYPE = "'gizmo' is not a type the authorization model defines"
NOT_A_CONTINUATION = "the continuation is not one a page of this read answered"


@pytest.fixture
def openfga_store(openfga_store: Any) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """The test's store, holding the former lineage account's `decider` before the catalog boots on it."""
    openfga_store.write(LINEAGE_DECIDES)
    return openfga_store


@pytest.fixture
def labelled(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The estate with two labels. alice curates `pii` and bob applies it. alice and the stewards role apply `restricted`."""
    catalog = governed_catalog
    catalog.store.write(ROOT_OWNS_THE_ESTATE)
    for user, relation, obj in (ALICE_CURATES_PII, BOB_APPLIES_PII, ALICE_APPLIES_RESTRICTED, STEWARDS_APPLY_RESTRICTED):
        written = catalog.client.post(TUPLES, json={"user": user, "relation": relation, "object": obj}, headers=catalog.bearer("root"))
        assert written.status_code == 200, written.text
    return catalog


@pytest.mark.parametrize(
    ("query", "tuples"),
    [
        pytest.param({"object": "classification:pii"}, {ALICE_CURATES_PII, BOB_APPLIES_PII}, id="one-object"),
        pytest.param({"user": "dex~alice", "object_type": "classification"}, {ALICE_CURATES_PII, ALICE_APPLIES_RESTRICTED}, id="a-subject-on-one-type"),
        pytest.param({"user": "role:stewards#assignee", "object_type": "classification"}, {STEWARDS_APPLY_RESTRICTED}, id="a-userset-on-one-type"),
        pytest.param(
            {},
            {ROOT_OWNS_THE_ESTATE, ALICE_CURATES_PII, BOB_APPLIES_PII, ALICE_APPLIES_RESTRICTED, STEWARDS_APPLY_RESTRICTED, *MIGRATIONS_RUN},
            id="the-whole-store",
        ),
    ],
)
def test_a_filter_openfga_reads_answers_the_tuples_it_names(
    labelled: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    query: dict[str, str],
    tuples: set[tuple[str, str, str]],
) -> None:
    answered = labelled.client.get(TUPLES, params=query, headers=labelled.bearer("root"))

    assert answered.status_code == 200, answered.text
    assert {(t["user"], t["relation"], t["object"]) for t in answered.json()["tuples"]} == tuples


@pytest.mark.parametrize(
    ("query", "detail"),
    [
        pytest.param({"object_type": "classification"}, TYPE_ALONE, id="a-type-alone"),
        pytest.param({"user": "dex~alice"}, USER_ALONE, id="a-subject-alone"),
        pytest.param({"user": "dex~alice", "object_type": "gizmo"}, NOT_A_TYPE, id="a-type-the-model-does-not-define"),
        pytest.param({"continuation": "x"}, NOT_A_CONTINUATION, id="a-continuation-openfga-never-gave"),
    ],
)
def test_a_filter_openfga_cannot_read_is_refused_naming_what_to_add(
    labelled: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    query: dict[str, str],
    detail: str,
) -> None:
    refused = labelled.client.get(TUPLES, params=query, headers=labelled.bearer("root"))

    body = refused.json()
    assert (refused.status_code, refused.headers["content-type"], body["code"], body["detail"]) == (400, PROBLEM, INVALID_INPUT, detail)


_WAREHOUSE = "warehouse:lance_catalog"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


@pytest.fixture
def named(governed_catalog: Any, tmp_path: Path) -> Any:
    """alice's namespace `db` with a namespace `inner`, a table `t` renamed to `u`, and a table `reg`.

    `reg` is registered at `ext/reg`, a location that names no uuid. bob is granted `reader` on `t` by name, and carol is
    granted the same and has it revoked.
    """
    catalog = governed_catalog
    catalog.store.write(ROOT_OWNS_THE_ESTATE)
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.ok("/v1/namespace/lance_catalog$db$inner/create", "alice", json={})
    catalog.create_table("alice", "lance_catalog$db$t")
    lance.write_dataset(_ROWS, str(tmp_path / "ext" / "reg"), data_storage_version="2.2", enable_stable_row_ids=True)
    with catalog.holding((catalog.person("alice"), "registrar", catalog.ESTATE)):
        catalog.ok("/v1/table/lance_catalog$db$reg/register", "alice", json={"location": "ext/reg"})
    for door, user in (("post", "bob"), ("post", "carol"), ("delete", "carol")):
        grant = {"user": catalog.person(user), "relation": "reader", "object": "table:lance_catalog$db$t"}
        answered = catalog.client.request(door.upper(), TUPLES, json=grant, headers=catalog.bearer("root"))
        assert answered.status_code == 200, answered.text
    catalog.ok("/v1/table/lance_catalog$db$t/rename", "alice", json={"new_table_name": "u"})
    return catalog


def test_the_browser_names_each_table_and_namespace_as_it_is_named_now_filters_by_name_and_revokes_a_tuple_as_answered(named: Any) -> None:
    table, registered = f"table:{named.uuid('table', 'lance_catalog$db$u', 'alice')}", f"table:{named.uuid('table', 'lance_catalog$db$reg', 'alice')}"
    namespace, inner = (
        f"namespace:{named.uuid('namespace', 'lance_catalog$db', 'alice')}",
        f"namespace:{named.uuid('namespace', 'lance_catalog$db$inner', 'alice')}",
    )

    page = named.client.get(TUPLES, headers=named.bearer("root"))

    assert page.status_code == 200, page.text
    alice, bob = named.person("alice"), named.person("bob")
    assert {(t["user"], t["relation"], t["object"], t["name"]) for t in page.json()["tuples"]} == {
        (fga_ids.user_object("dex~root"), "owner", "estate:rask", None),
        (alice, "owner", namespace, "lance_catalog$db"),
        (_WAREHOUSE, "parent", namespace, "lance_catalog$db"),
        (namespace, "child", _WAREHOUSE, None),
        (alice, "owner", inner, "lance_catalog$db$inner"),
        (namespace, "parent", inner, "lance_catalog$db$inner"),
        (inner, "child", namespace, "lance_catalog$db"),
        (alice, "owner", table, "lance_catalog$db$u"),
        (bob, "reader", table, "lance_catalog$db$u"),
        (namespace, "parent", table, "lance_catalog$db$u"),
        (table, "child", namespace, "lance_catalog$db"),
        (alice, "owner", registered, "lance_catalog$db$reg"),
        (namespace, "parent", registered, "lance_catalog$db$reg"),
        (registered, "child", namespace, "lance_catalog$db"),
        *((user, relation, obj, None) for user, relation, obj in MIGRATIONS_RUN),
    }
    by_name = named.client.get(TUPLES, params={"object": "table:lance_catalog$db$u"}, headers=named.bearer("root")).json()
    assert by_name == named.client.get(TUPLES, params={"object": table}, headers=named.bearer("root")).json()
    assert {t["user"] for t in by_name["tuples"]} == {alice, bob, namespace}
    # The delete door takes a tuple exactly as the browser answered it, with the name beside the object.
    answered = next(t for t in by_name["tuples"] if t["user"] == bob)
    revoked = named.client.request("DELETE", TUPLES, json=answered, headers=named.bearer("root"))
    assert revoked.status_code == 200, revoked.text
    after = named.client.get(TUPLES, params={"object": table}, headers=named.bearer("root")).json()
    assert {t["user"] for t in after["tuples"]} == {alice, namespace}
