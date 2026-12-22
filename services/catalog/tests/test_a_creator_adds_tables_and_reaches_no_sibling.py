"""A creator adds tables and namespaces where it was granted, owns them, and reaches no table it did not make.

It is the rung for a pipeline that only adds tables. Here alice owns the namespace and grants pat `creator` on it.
"""

from typing import Any

import pyarrow as pa

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: The Lance Namespace spec's code for a refused caller.
PERMISSION_DENIED = 15
#: Its code for a table that is not there.
TABLE_NOT_FOUND = 4
#: Its code for a name a table already holds.
TABLE_ALREADY_EXISTS = 5


def test_a_creator_makes_and_owns_its_tables_and_neither_sees_nor_reads_nor_writes_a_sibling(governed_catalog: Any) -> None:  # noqa: ANN401
    catalog, alice, pat = governed_catalog, governed_catalog.bearer("alice"), governed_catalog.bearer("pat")
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    sibling = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert sibling.status_code == 200, sibling.text
    granted = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/grant", json={"user": "dex~pat", "relation": "creator"}, headers=alice)
    assert granted.status_code == 200, granted.text

    made = catalog.client.post("/v1/table/lance_catalog$db$mine/create", content=rows, headers={**pat, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    nested = catalog.client.post("/v1/namespace/lance_catalog$db$sub/create", json={}, headers=pat)
    container = catalog.client.post("/v1/namespace/lance_catalog$db/describe", json={}, headers=pat)
    own = catalog.client.post("/v1/table/lance_catalog$db$mine/count_rows", json={}, headers=pat)
    seen = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=pat)
    read = catalog.client.post("/v1/table/lance_catalog$db$t/count_rows", json={}, headers=pat)
    written = catalog.client.post(
        "/v1/table/lance_catalog$db$t/insert", params={"mode": "append"}, content=rows, headers={**pat, "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    regrant = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/grant", json={"user": "dex~sam", "relation": "creator"}, headers=pat)

    assert (made.status_code, nested.status_code, container.status_code, own.text) == (200, 200, 200, "1"), (made.text, nested.text, container.text)
    refusals = [(answer.status_code, answer.json().get("code")) for answer in (seen, read, written, regrant)]
    # A table pat may not see is answered as an absent name is; the namespace, which pat sees, names what is missing.
    assert refusals == [*[(404, TABLE_NOT_FOUND)] * 3, (403, PERMISSION_DENIED)], [answer.text for answer in (seen, read, written, regrant)]
    after = catalog.client.post("/v1/table/lance_catalog$db$t/count_rows", json={}, headers=alice)
    assert after.text == "1", "the refused insert must have written nothing"


def test_a_creator_neither_writes_a_siblings_declared_table_nor_learns_where_a_kept_one_lives(governed_catalog: Any) -> None:  # noqa: ANN401
    """A create of rows into a table alice only declared is a write to it, which pat may not do. An `ExistOk` that keeps a
    table answers its location and version, which describe hides from pat, so he is told only that the name is taken."""
    catalog, alice, pat = governed_catalog, governed_catalog.bearer("alice"), governed_catalog.bearer("pat")
    rows, arrow = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())})), {"Content-Type": ARROW_STREAM_MEDIA_TYPE}
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.ok("/v1/table/lance_catalog$db$t/create", "alice", content=rows, headers=arrow)
    catalog.ok("/v1/table/lance_catalog$db$d/declare", "alice", json={})
    catalog.ok("/management/v1/namespace/lance_catalog$db/access/grant", "alice", json={"user": "dex~pat", "relation": "creator"})

    into_declared = catalog.client.post("/v1/table/lance_catalog$db$d/create", content=rows, headers={**pat, **arrow})
    kept = catalog.client.post("/v1/table/lance_catalog$db$t/create", params={"mode": "exist_ok"}, content=rows, headers={**pat, **arrow})
    taken = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=rows, headers={**pat, **arrow})
    declared_after = catalog.client.post("/v1/table/lance_catalog$db$d/describe", json={}, headers=alice)

    assert (into_declared.status_code, into_declared.json()["code"]) == (403, PERMISSION_DENIED), into_declared.text
    assert declared_after.json().get("version") is None, "the refused create must have written no version"
    assert (kept.status_code, kept.json()["code"], kept.json()["detail"]) == (taken.status_code, taken.json()["code"], taken.json()["detail"]), kept.text
    assert (kept.status_code, kept.json()["code"]) == (409, TABLE_ALREADY_EXISTS)
    mine = catalog.client.post("/v1/table/lance_catalog$db$t/create", params={"mode": "exist_ok"}, content=rows, headers={**alice, **arrow})
    assert (mine.status_code, mine.json()["version"]) == (200, 1), mine.text
