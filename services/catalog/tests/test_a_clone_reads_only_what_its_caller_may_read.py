"""A shallow clone is registered only by a caller who may read and tag its source.

A clone reads its source's files in place, and registering it tags the version it reads on the source, which holds off the
source's cleanup and its drop. A reader who could register a clone would pin the owner's table.

The refusal reads the same whether or not a governed table stands at the source's root, and names only that root, which the
caller's own manifest holds.
"""

from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed import fga_ids
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.postgres_server import PostgresDatabase


#: The Lance Namespace spec's code for a refusal on authorization (`spec.yaml`).
PERMISSION_DENIED = 15


def _source_root(clone: Path) -> str:
    """The root the clone's first transaction names as its source, as pylance reads it."""
    dataset = lance.dataset(str(clone))
    first = min(int(entry["version"]) for entry in dataset.versions())
    transaction = dataset.read_transaction(first)
    assert transaction is not None and isinstance(transaction.operation, lance.LanceOperation.Clone)
    return str(transaction.operation.ref_path)


@pytest.fixture
def cloned(governed_catalog: Any, tmp_path: Path) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's `db$src` with a shallow clone of it at `clone`, and a clone of an ungoverned dataset at `stray`.

    alice, carol, bob and dave may each register in `db2`, and erin holds the warehouse's part of that right. On `db`, carol
    holds nothing, bob reads, and dave only tags `src`.
    """
    catalog = governed_catalog
    alice = catalog.bearer("alice")
    catalog.store.write(*((catalog.person(who), "registrar", catalog.ESTATE) for who in ("alice", "bob", "carol", "dave", "erin")))
    for namespace in ("db", "db2"):
        assert catalog.create_in_the_estate("alice", namespace).status_code == 200
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    created = catalog.client.post(
        "/v1/table/lance_catalog$db$src/create", content=encode_arrow_stream(rows), headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    assert created.status_code == 200, created.text
    source = lance.dataset(created.json()["location"])
    source.shallow_clone(str(tmp_path / "clone"), source.version)
    ungoverned = lance.write_dataset(rows, str(tmp_path / "raw"), data_storage_version="2.2", enable_stable_row_ids=True)
    ungoverned.shallow_clone(str(tmp_path / "stray"), ungoverned.version)
    for user, namespace, relation in (
        ("carol", "lance_catalog$db2", "modifier"),
        ("bob", "lance_catalog$db2", "modifier"),
        ("bob", "lance_catalog$db", "reader"),
        ("dave", "lance_catalog$db2", "modifier"),
    ):
        granted = catalog.client.post(f"/management/v1/namespace/{namespace}/access/grant", json={"user": f"dex~{user}", "relation": relation}, headers=alice)
        assert granted.status_code == 200, granted.text
    described = catalog.client.post("/v1/table/lance_catalog$db$src/describe", json={}, headers=alice)
    catalog.store.write((catalog.person("dave"), "tagger", fga_ids.table_object(described.json()["properties"][UUID_PROPERTY])))
    return catalog


@pytest.mark.parametrize(
    ("who", "dataset", "lacking"),
    [
        pytest.param("carol", "clone", "can_read_data", id="a-caller-with-no-grant-on-the-source"),
        pytest.param("bob", "clone", "can_create_tag", id="a-reader-of-the-source"),
        pytest.param("dave", "clone", "can_read_data", id="a-tagger-who-may-not-read-the-source"),
        pytest.param("carol", "stray", "can_read_data", id="a-source-no-table-holds"),
    ],
)
def test_a_clone_is_registered_only_by_a_caller_who_may_read_and_tag_its_source(  # noqa: PLR0913 — the case and what it reads
    cloned: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    tmp_path: Path,
    who: str,
    dataset: str,
    lacking: str,
    catalog_database: PostgresDatabase,
) -> None:
    refused = cloned.client.post(f"/v1/table/lance_catalog$db2${dataset}/register", json={"location": dataset}, headers=cloned.bearer(who))

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (403, "application/problem+json", PERMISSION_DENIED), refused.text
    assert refused.json()["detail"] == f"{lacking} required on {_source_root(tmp_path / dataset)}"
    absent = cloned.client.post(f"/v1/table/lance_catalog$db2${dataset}/describe", json={}, headers=cloned.bearer("alice"))
    assert absent.status_code == 404, f"the refused registration was left attached: {absent.text}"
    assert seeding.table_at(catalog_database.url, str(tmp_path / dataset)) is None, "the refused registration held the clone's location before it was asked"


def test_registering_bytes_asks_the_namespaces_modifier_and_a_right_on_the_warehouse(cloned: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A register attaches bytes that already lie anywhere in the warehouse's bucket. erin is a registrar of the warehouse
    who may only write in the namespace, and mona a modifier of the namespace alone: neither registers, nor learns whether
    anything lies at the location."""

    def register(who: str, location: str) -> tuple[int, str | None]:
        answer = cloned.client.post("/v1/table/lance_catalog$db2$raw/register", json={"location": location}, headers=cloned.bearer(who))
        return answer.status_code, answer.json().get("detail")

    for who, relation in (("erin", "writer"), ("mona", "modifier")):
        cloned.ok("/management/v1/namespace/lance_catalog$db2/access/grant", "alice", json={"user": f"dex~{who}", "relation": relation})
    cloned.create_table("erin", "lance_catalog$db2$made")

    refused = {(who, location): register(who, location) for who in ("erin", "mona") for location in ("raw", "nothing-there")}

    assert refused == {
        **{("erin", location): (403, "can_register_table required on namespace:lance_catalog$db2") for location in ("raw", "nothing-there")},
        **{("mona", location): (403, f"can_register_table required on {cloned.ESTATE}") for location in ("raw", "nothing-there")},
    }
    with cloned.holding((cloned.person("mona"), "registrar", cloned.ESTATE)):
        assert register("mona", "raw") == (200, None)


def test_a_clone_of_a_clone_is_refused_a_caller_who_holds_nothing_on_the_first_source(cloned: Any, tmp_path: Path) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A clone of a clone reads the first source's files too, and registering it tags that source."""
    alice = cloned.bearer("alice")
    assert cloned.client.post("/v1/table/lance_catalog$db2$clone/register", json={"location": "clone"}, headers=alice).status_code == 200
    # The registration confirmed the clone's link to the table it reads through.
    upstream = cloned.client.get("/management/v1/table/lance_catalog$db2$clone/upstream", headers=alice).json()
    assert ([table["name"] for table in upstream["tables"]], [link["commit"] for link in upstream["links"]]) == (["lance_catalog$db$src"], [None])
    # That link, which no declaration stands beside, is what holds an erasure of the source until the clone follows it.
    clone_uuid = cloned.client.post("/v1/table/lance_catalog$db2$clone/describe", json={}, headers=alice).json()["properties"][UUID_PROPERTY]
    recorded = cloned.client.post("/management/v1/table/lance_catalog$db$src/erasure", json={"predicate": "id = 99"}, headers=alice)
    assert recorded.status_code == 202, recorded.text
    verified = cloned.client.post(
        f"/management/v1/table/lance_catalog$db$src/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": "id = 99"}, headers=alice
    ).json()
    derived = [(surface["surface"], surface["outcome"]) for surface in verified["report"]["surfaces"] if surface["surface"].startswith("derived")]
    assert (derived, verified["obligation"]["state"]) == ([(f"derived:{clone_uuid}", "failed")], "open"), verified
    granted = cloned.client.post("/management/v1/namespace/lance_catalog$db2/access/grant", json={"user": "dex~carol", "relation": "owner"}, headers=alice)
    assert granted.status_code == 200, granted.text
    between = lance.dataset(str(tmp_path / "clone"))
    between.shallow_clone(str(tmp_path / "second"), between.version)
    first_source = cloned.client.post("/v1/table/lance_catalog$db$src/describe", json={}, headers=alice).json()["location"]

    refused = cloned.client.post("/v1/table/lance_catalog$db2$second/register", json={"location": "second"}, headers=cloned.bearer("carol"))

    assert (refused.status_code, refused.json().get("detail")) == (403, f"can_read_data required on {first_source}"), refused.text


def test_a_refusal_names_the_nearest_source_and_not_what_that_source_reads_through(cloned: Any, tmp_path: Path) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The sources are asked in the order the clone reads through them. erin reads the clone between and may not tag it, so she
    is refused there and learns nothing of what that clone reads through."""
    alice = cloned.bearer("alice")
    assert cloned.client.post("/v1/table/lance_catalog$db2$clone/register", json={"location": "clone"}, headers=alice).status_code == 200
    assert cloned.create_in_the_estate("alice", "db3").status_code == 200
    for namespace, relation in (("lance_catalog$db2", "reader"), ("lance_catalog$db3", "modifier")):
        granted = cloned.client.post(f"/management/v1/namespace/{namespace}/access/grant", json={"user": "dex~erin", "relation": relation}, headers=alice)
        assert granted.status_code == 200, granted.text
    between = lance.dataset(str(tmp_path / "clone"))
    between.shallow_clone(str(tmp_path / "second"), between.version)
    assert cloned.client.post("/v1/table/lance_catalog$db$src/deregister", json={}, headers=alice).status_code == 200

    refused = cloned.client.post("/v1/table/lance_catalog$db3$second/register", json={"location": "second"}, headers=cloned.bearer("erin"))

    assert (refused.status_code, refused.json().get("detail")) == (403, f"can_create_tag required on {_source_root(tmp_path / 'second')}"), refused.text


def test_a_location_a_clone_holds_is_refused_as_held_and_not_read_for_its_source(cloned: Any, tmp_path: Path) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A held location is refused before its dataset is read, so the caller learns nothing of what the clone there reads."""
    assert cloned.client.post("/v1/table/lance_catalog$db2$clone/register", json={"location": "clone"}, headers=cloned.bearer("alice")).status_code == 200

    refused = cloned.client.post("/v1/table/lance_catalog$db2$copy/register", json={"location": "clone"}, headers=cloned.bearer("carol"))

    assert (refused.status_code, refused.headers["content-type"]) == (400, "application/problem+json"), refused.text
    assert _source_root(tmp_path / "clone") not in refused.text, f"the refusal names the source the held location clones: {refused.text}"
