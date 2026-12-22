"""A transaction's id is `<table id>$<transaction>`, and its doors authorize the table the id names.

A writer who alters a transaction is answered 406: the `dir` backend (pylance 13.0.0) says SUCCEEDED to an alter and applies
nothing, so passing its answer on would be a lie.
"""

from typing import Any

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: The Lance Namespace spec's error codes a stock client reads.
UNSUPPORTED, INVALID_INPUT, PERMISSION_DENIED = 0, 13, 15

#: The transaction the table's create committed, named by the version it made.
TRANSACTION = "lance_catalog$db1$t$1"

CANCEL = {"actions": [{"setStatusAction": {"status": "Canceled"}}]}


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """`lance_catalog$db1$t`, which alice owns and bob reads."""
    alice = governed_catalog.bearer("alice")
    client = governed_catalog.client
    assert governed_catalog.create_in_the_estate("alice", "db1").status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    created = client.post("/v1/table/lance_catalog$db1$t/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    granted = client.post("/management/v1/table/lance_catalog$db1$t/access/grant", json={"user": "dex~bob", "relation": "reader"}, headers=alice)
    assert granted.status_code == 200, granted.text
    return governed_catalog


@pytest.mark.parametrize("caller", ["alice", "bob"], ids=["the-owner", "a-reader"])
def test_a_holder_of_the_tables_read_rung_describes_its_transaction(estate: Any, caller: str) -> None:
    answered = estate.client.post(f"/v1/transaction/{TRANSACTION}/describe", json={}, headers=estate.bearer(caller))

    assert answered.status_code == 200, answered.text
    assert (answered.json()["status"].lower(), answered.json()["properties"]["version"]) == ("succeeded", "1")


@pytest.mark.parametrize(
    ("caller", "door", "body", "status", "code"),
    [
        pytest.param("carol", "describe", {}, 403, PERMISSION_DENIED, id="describe-refuses-a-caller-holding-nothing-on-the-table"),
        pytest.param("alice", "alter", CANCEL, 406, UNSUPPORTED, id="alter-is-declined-past-the-writer-rung"),
        pytest.param("bob", "alter", CANCEL, 403, PERMISSION_DENIED, id="alter-refuses-a-reader"),
    ],
)
def test_a_transaction_door_answers_on_the_tables_rung(estate: Any, caller: str, door: str, body: dict[str, Any], status: int, code: int) -> None:
    answered = estate.client.post(f"/v1/transaction/{TRANSACTION}/{door}", json=body, headers=estate.bearer(caller))

    assert (answered.status_code, answered.json()["code"]) == (status, code), answered.text


@pytest.mark.parametrize("door", ["describe", "alter"])
def test_a_transaction_id_naming_no_table_is_refused_before_any_grant(estate: Any, door: str) -> None:
    answered = estate.client.post(f"/v1/transaction/1/{door}", json=CANCEL, headers=estate.bearer("alice"))

    assert (answered.status_code, answered.json()["code"]) == (400, INVALID_INPUT), answered.text
