"""A search answers only the tables its caller may describe. A warehouse's statistics count every table and namespace in it,
and name only the namespaces the caller may describe.

alice administers the project and owns everything, bob reads `Orders`, carol reads `refunds`, dave holds nothing.
"""

import base64
import json
import logging
import uuid
from typing import Any, Final

import boto3
import pytest
from fastapi.testclient import TestClient
from lance_namespace import InternalError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.exceptions import ApiException

from catalog.services import table_claims
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding
from tests.governed_catalog import ROWS, GovernedCatalog
from tests.postgres_server import PostgresDatabase


WAREHOUSE: Final = "acme-bucket"
PROJECT: Final = "acme"
SALES, EU, HR = f"{WAREHOUSE}$sales", f"{WAREHOUSE}$sales$eu", f"{WAREHOUSE}$hr"
ORDERS, REFUNDS, ORDERS_EU, STAFF = f"{SALES}$Orders", f"{SALES}$refunds", f"{EU}$orders_eu", f"{HR}$staff"


@pytest.fixture
def warehouse(governed_catalog: GovernedCatalog) -> WarehouseRecord:
    """Warehouse `WAREHOUSE` of project `PROJECT`."""
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})


@pytest.fixture
def estate(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord) -> GovernedCatalog:
    """Namespaces `sales`, `sales$eu` and `hr` holding four tables, `refunds` labelled `pii`."""
    catalog, project = governed_catalog, f"project:{PROJECT}"
    catalog.store.write(
        (project, "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person("alice"), "admin", project),
        (catalog.person("alice"), "writer", f"warehouse:{WAREHOUSE}"),
    )
    for namespace in (SALES, EU, HR):
        catalog.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
    for table in (ORDERS, REFUNDS, ORDERS_EU, STAFF):
        catalog.ok(f"/v1/table/{table}/create", "alice", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
    catalog.ok(f"/management/v1/projects/{PROJECT}/labels/define", "alice", json={"name": "pii", "scope": ["table"], "kind": "marker"})
    catalog.ok(f"/management/v1/table/{REFUNDS}/labels/set", "alice", json={"name": "pii"})
    catalog.store.write(
        (catalog.person("bob"), "reader", f"table:{catalog.uuid('table', ORDERS, 'alice')}"),
        (catalog.person("carol"), "reader", f"table:{catalog.uuid('table', REFUNDS, 'alice')}"),
    )
    return catalog


def _get(catalog: GovernedCatalog, path: str, user_id: str, **params: str) -> tuple[int, Any]:
    answer = catalog.client.get(path, params=params, headers=catalog.bearer(user_id))
    return answer.status_code, answer.json()


def _found(catalog: GovernedCatalog, user_id: str, **params: str) -> list[str]:
    status, body = _get(catalog, "/management/v1/tables", user_id, **params)
    assert status == 200, body
    return [table["name"] for table in body["tables"]]


def test_a_search_finds_by_name_uuid_place_and_label_and_answers_only_what_its_caller_may_see(estate: GovernedCatalog) -> None:
    """`refunds` is protected, which each page says of its tables to whoever sees them. A protection set on the namespace is the
    namespace's own."""
    estate.ok(f"/management/v1/table/{REFUNDS}/protection", "alice", json={"protected": True})
    estate.ok(f"/management/v1/namespace/{HR}/protection", "alice", json={"protected": True})
    _, everything = _get(estate, "/management/v1/tables", "alice")
    assert {table["name"]: table["protected"] for table in everything["tables"]} == {ORDERS: False, REFUNDS: True, ORDERS_EU: False, STAFF: False}
    _, carols = _get(estate, "/management/v1/tables", "carol")
    assert [(table["name"], table["protected"]) for table in carols["tables"]] == [(REFUNDS, True)]
    assert _get(estate, f"/management/v1/table/{REFUNDS}/protection", "carol") == (200, {"id": REFUNDS, "protected": True, "set_by": estate.person("alice")})
    staff = estate.uuid("table", STAFF, "alice")
    first_status, first = _get(estate, "/management/v1/tables", "alice", namespace=SALES, limit="2")
    rest = _found(estate, "alice", namespace=SALES, limit="2", page_token=first["page_token"])
    forged = base64.urlsafe_b64encode(json.dumps({"name": STAFF, "uuid": staff}).encode()).decode()
    refused = [
        _get(estate, "/management/v1/tables", "alice", page_token="not-a-token")[0],
        _get(estate, "/management/v1/tables", "alice", page_token=forged)[0],
        _get(estate, "/management/v1/tables", "alice", q="x" * 256)[0],
        _get(estate, "/v1/table", "alice", page_token=first["page_token"])[0],
    ]

    assert (
        _found(estate, "alice", q="ORDERS"),
        _found(estate, "bob", q="orders"),
        _found(estate, "carol", q="orders"),
        _found(estate, "dave", q="orders"),
        _found(estate, "alice", q=staff),
        _found(estate, "alice", warehouse=WAREHOUSE, label="pii"),
        _found(estate, "bob", label="pii"),
    ) == ([ORDERS, ORDERS_EU], [ORDERS], [], [], [STAFF], [REFUNDS], [])
    assert (first_status, [table["name"] for table in first["tables"]], rest) == (200, [ORDERS, ORDERS_EU], [REFUNDS])
    assert refused == [400, 400, 400, 400]


def test_the_list_of_every_table_answers_what_its_caller_may_see_whatever_state_a_warehouse_is_in(estate: GovernedCatalog) -> None:
    """A describer of a table may see its name. The doors on a table of a deactivated warehouse are what refuse."""
    assert estate.create_in_the_estate("alice", "db").status_code == 200
    estate.ok("/v1/table/lance_catalog$db$own/create", "alice", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
    estate.ok(f"/management/v1/warehouses/{WAREHOUSE}/deactivate", "alice")

    alice, bob, dave = (_get(estate, "/v1/table", person) for person in ("alice", "bob", "dave"))

    assert alice == (200, {"tables": [STAFF, ORDERS, ORDERS_EU, REFUNDS, "lance_catalog$db$own"]})
    assert (bob, dave) == ((200, {"tables": [ORDERS]}), (200, {"tables": []}))


def _unanswered(*_args: object, **_kwargs: object) -> bool:
    raise ServiceUnavailableError("the catalog's database did not answer")


def _begun(database: PostgresDatabase, name: str, *, step: str) -> str:
    """The uuid of a row as a create or register leaves it before it records its table under `name`."""
    begun = str(uuid.uuid4())
    seeding.put_table(database.url, begun, name=name, location=f"s3://{_place(name, begun)}")
    seeding.owe_table_step(database.url, begun, step=step, by=str(uuid.uuid4()))
    return begun


def _place(name: str, begun: str) -> str:
    """Where `_begun` puts a table, as its row holds it: beneath its warehouse's id."""
    return f"{name.partition('$')[0]}/{begun}"


def _delete_bucket(endpoint_url: str, bucket: str) -> None:
    s3 = boto3.client("s3", endpoint_url=endpoint_url, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    for held in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=held["Key"])
    s3.delete_bucket(Bucket=bucket)


async def _no_object_list(*_args: object, **_kwargs: object) -> None:
    raise ApiException(status=503, reason="Service Unavailable")


def test_a_table_with_an_unfinished_step_is_listed_only_where_its_name_opens_it(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step of a create that answered 200 stays owed when the database refuses to clear it."""
    late = f"{SALES}$late"
    with monkeypatch.context() as patched:
        patched.setattr(table_claims, "settle", _unanswered)
        estate.ok(f"/v1/table/{late}/create", "alice", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
    # Neither opens: nothing is recorded under the first name yet, and the second is another table's.
    for begun in (_begun(catalog_database, f"{SALES}$uploading", step="create"), _begun(catalog_database, ORDERS, step="register")):
        estate.store.write((estate.person("alice"), "owner", f"table:{begun}"))

    listed = _get(estate, "/v1/table", "alice")
    found = _found(estate, "alice")

    assert found == [STAFF, ORDERS, ORDERS_EU, late, REFUNDS]
    assert listed == (200, {"tables": found})


def test_a_warehouse_whose_bucket_is_gone_costs_a_listing_only_the_tables_no_request_finished(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, moto_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The store tells whether an unfinished table's name opens it, and whether a table was ever written. Where it tells
    nothing, a list that left the written table out would say that it does not exist.

    Lance raises another error where the catalog had read the bucket before than where it had not. With no list from
    OpenFGA to narrow it, bob's page reaches the tables he may not see.
    """
    unfinished, written = [], "read$n$written"
    for warehouse in ("read", "unread"):
        bucket = estate.serve_warehouse({"id": warehouse, "project": PROJECT}).bucket
        if warehouse == "read":
            estate.store.write((estate.person("alice"), "writer", f"warehouse:{warehouse}"))
            estate.ok(f"/v1/namespace/{warehouse}$n/create", "alice", json={})
            estate.ok(f"/v1/table/{written}/create", "alice", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
        name = f"{warehouse}$n$begun"
        begun = _begun(catalog_database, name, step="create")
        estate.store.write((estate.person("alice"), "owner", f"table:{begun}"))
        unfinished.append((name, begun, _place(name, begun), True))
        _delete_bucket(moto_url, bucket)
    monkeypatch.setattr(OpenFgaClient, "list_objects", _no_object_list)
    monkeypatch.setattr(estate.client._transport, "raise_server_exceptions", False)

    def unreadable() -> list[tuple[str, str, str, bool]]:
        logged = [vars(record) for record in caplog.records if record.levelno == logging.ERROR and record.message == "listing_unreadable_table"]
        return sorted((record["object_name"], record["object_uuid"], record["location"], record["left_out"]) for record in logged)

    alice = _get(estate, "/v1/table", "alice")
    of_alice = unreadable()
    alice_searching = _get(estate, "/management/v1/tables", "alice")
    caplog.clear()
    alice_of_written = _get(estate, "/v1/table", "alice", include_declared="false")
    of_alice_of_written = unreadable()
    caplog.clear()
    bob, bob_searching = _get(estate, "/v1/table", "bob"), _get(estate, "/management/v1/tables", "bob")
    bob_of_written = _get(estate, "/v1/table", "bob", include_declared="false")

    standing = [STAFF, ORDERS, ORDERS_EU, REFUNDS, written]
    assert (bob, bob_of_written) == ((200, {"tables": [ORDERS]}), (200, {"tables": [ORDERS]}))
    assert (alice, alice_of_written) == ((200, {"tables": standing}), (200, {"tables": standing}))
    assert [(status, [table["name"] for table in body["tables"]]) for status, body in (alice_searching, bob_searching)] == [(200, standing), (200, [ORDERS])]
    assert (of_alice, unreadable()) == (unfinished, [])
    assert [(name, out) for name, _, _, out in of_alice_of_written] == [("read$n$begun", True), (written, False), ("unread$n$begun", True)]


@pytest.mark.parametrize(
    ("failure", "answer"),
    [
        pytest.param(ServiceUnavailableError("the catalog's database did not answer"), (503, 17), id="no-answer"),
        pytest.param(
            InternalError(
                'Internal error: Failed to check dataset staleness: IO { source: Generic { store: "S3", source: '
                "RetryError(RetryErrorImpl { method: HEAD, inner: Status { status: 503, body: None } }) } }"
            ),
            (503, 17),
            id="outage-in-lances-words",
        ),
        pytest.param(RuntimeError("cannot schedule new futures after shutdown"), (500, 18), id="fault-of-the-catalog"),
    ],
)
def test_a_lookup_that_fails_for_now_or_by_our_fault_fails_the_page_and_never_shortens_the_list(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, failure: Exception, answer: tuple[int, int]
) -> None:
    """A 200 without the table would say it does not exist."""
    estate.store.write((estate.person("alice"), "owner", f"table:{_begun(catalog_database, f'{SALES}$uploading', step='create')}"))
    monkeypatch.setattr(estate.client._transport, "raise_server_exceptions", False)

    def fails(*_args: object) -> None:
        raise failure

    monkeypatch.setattr(table_claims, "resolve", fails)

    status, body = _get(estate, "/v1/table", "alice")

    assert (status, body.get("code")) == answer


def test_with_authorization_off_every_table_that_opens_is_listed_and_no_create_under_way(
    real_ns_client: TestClient, catalog_database: PostgresDatabase
) -> None:
    client = real_ns_client
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    for table in ("users", "orders"):
        created = client.post(f"/v1/table/lance_catalog$db${table}/create", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
        assert created.status_code == 200, created.text
    _begun(catalog_database, "lance_catalog$db$uploading", step="create")

    listed, found = client.get("/v1/table").json(), client.get("/management/v1/tables").json()

    assert listed == {"tables": ["lance_catalog$db$orders", "lance_catalog$db$users"]}
    assert [table["name"] for table in found["tables"]] == listed["tables"]


def test_a_warehouses_statistics_count_what_it_holds_and_name_only_what_the_caller_may_describe(estate: GovernedCatalog) -> None:
    path = f"/management/v1/warehouses/{WAREHOUSE}/statistics"

    alice, bob = _get(estate, path, "alice"), _get(estate, path, "bob")
    bob_in_sales, bob_in_hr = _get(estate, path, "bob", namespace=SALES), _get(estate, path, "bob", namespace=HR)
    dave = _get(estate, path, "dave")

    everything = {"warehouse": WAREHOUSE, "tables": 4, "namespaces": 3}
    assert alice == (
        200,
        {
            **everything,
            "children": [{"namespace": HR, "tables": 1, "namespaces": 0}, {"namespace": SALES, "tables": 3, "namespaces": 1}],
        },
    )
    assert bob == (200, {**everything, "children": [{"namespace": SALES, "tables": 3, "namespaces": 1}]})
    assert bob_in_sales == (200, {"warehouse": WAREHOUSE, "namespace": SALES, "tables": 3, "namespaces": 1, "children": []})
    assert (bob_in_hr[0], bob_in_hr[1]["code"], dave[0], dave[1]["code"]) == (404, 1, 403, 15)
