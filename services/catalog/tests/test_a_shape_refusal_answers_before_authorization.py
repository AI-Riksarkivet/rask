"""A request that names nothing a door can name is refused 400 before any permission is asked.

A 403 would send the caller to ask for a grant that cannot help. Bob holds no grant here, so if authorization came first
each case would answer 403. A namespace id of one segment is a warehouse, and a table's id has three segments at least.
"""

from typing import Any

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: The spec's code for a malformed request, which a stock client reads.
INVALID_INPUT = 13


@pytest.fixture
def estate(governed_catalog: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """`lance_catalog$db1` with the table `lance_catalog$db1$t`, both alice's, and `LANCE_NS_DELIMITER` at `.`, which the
    catalog must ignore: the spec's delimiter is `$`."""
    alice = governed_catalog.bearer("alice")
    client = governed_catalog.client
    assert governed_catalog.create_in_the_estate("alice", "db1").status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    created = client.post("/v1/table/lance_catalog$db1$t/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    # Settings are read per request, so the next request is served under this environment.
    monkeypatch.setenv("LANCE_NS_DELIMITER", ".")
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    return governed_catalog


@pytest.mark.parametrize(
    ("door", "body", "named"),
    [
        pytest.param("/v1/table/lance_catalog$db1$t/describe?delimiter=.", {}, "'$'", id="a-delimiter-other-than-the-spec's"),
        pytest.param("/v1/table/lance_catalog$db1$t%01/declare", {}, "control character", id="a-path-id-that-is-not-a-name"),
        pytest.param("/v1/table/lance_catalog$db1$t/rename", {"new_table_name": " t2"}, "whitespace", id="a-rename-destination-that-is-not-a-name"),
        pytest.param(
            "/v1/table/batch-commit", {"operations": [{"declare_table": {"id": ["lance_catalog", "db1", "t/2"]}}]}, "'/'", id="a-batch-id-that-is-not-a-name"
        ),
        pytest.param(
            "/v1/table/batch-commit",
            {"operations": [{"declare_table": {"id": ["lance_catalog", "db1", f"t{n}"]}} for n in range(101)]},
            "at most 100",
            id="a-batch-naming-more-tables-than-one-request-resolves",
        ),
        pytest.param("/v1/namespace/lance_catalog/drop", {}, "/management/v1/warehouses", id="a-warehouse-named-at-a-namespace-door-that-changes-it"),
        pytest.param("/v1/table/lance_catalog$t/describe", {}, "is not inside a namespace of a warehouse", id="a-table-in-no-namespace-of-a-warehouse"),
    ],
)
def test_a_request_naming_what_no_door_can_name_is_refused_before_authorization(estate: Any, door: str, body: dict[str, Any], named: str) -> None:
    refused = estate.client.post(door, json=body, headers=estate.bearer("bob"))

    assert (refused.status_code, refused.headers["content-type"]) == (400, "application/problem+json"), refused.text
    assert refused.json()["code"] == INVALID_INPUT, refused.text
    assert named in refused.json()["detail"], refused.text
