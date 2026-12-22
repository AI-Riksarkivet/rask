"""A write that would repeat a table's primary key is refused, whether the repeat is in its own rows or in the table.

Lance records a primary key and checks it on no write. Once a key is repeated it refuses every merge that carries it as
ambiguous, so the catalog's doors must keep keys unique, also when two inserts race.
"""

import threading
from collections.abc import Callable
from pathlib import Path

import httpx2
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$keyed$t"
_SCHEMA = pa.schema([pa.field("id", pa.int64(), nullable=False, metadata={"lance-schema:unenforced-primary-key": "true"}), pa.field("v", pa.string())])

type Act = Callable[[TestClient, str], list[httpx2.Response]]


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "v": [f"v{i}" for i in ids]}, schema=_SCHEMA)


def _create(client: TestClient, *ids: int, mode: str = "Create") -> httpx2.Response:
    return client.post(f"/v1/table/{TABLE}/create", params={"mode": mode}, content=encode_arrow_stream(_rows(*ids)), headers=ARROW)


def _insert(client: TestClient, *ids: int, context: dict[str, str] | None = None) -> httpx2.Response:
    return client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(*ids)), headers={**ARROW, **(context or {})})


def _merge(client: TestClient, *ids: int, on: tuple[str, ...] = ("id",), v: str | None = None) -> httpx2.Response:
    params = {"on": list(on), "when_matched_update_all": "true", "when_not_matched_insert_all": "true"}
    rows = _rows(*ids) if v is None else pa.table({"id": pa.array(ids, pa.int64()), "v": [v] * len(ids)}, schema=_SCHEMA)
    return client.post(f"/v1/table/{TABLE}/merge_insert", params=params, content=encode_arrow_stream(rows), headers=ARROW)


def _update(client: TestClient, predicate: str, column: str, value: str) -> httpx2.Response:
    return client.post(f"/v1/table/{TABLE}/update", json={"predicate": predicate, "updates": [[column, value]]})


def _files_no_version_names(location: str) -> tuple[list[str], list[str]]:
    """The transaction files and data files at `location` that no version of the table names."""
    root = Path(location.removeprefix("file://"))
    dataset = lance.dataset(location)
    versions = [v["version"] for v in dataset.versions()]
    uuids = {t.uuid for t in (dataset.read_transaction(v) for v in versions) if t is not None}
    named = {f.path for v in versions for fragment in dataset.checkout_version(v).get_fragments() for f in fragment.data_files()}
    transactions = sorted(p.name for p in (root / "_transactions").iterdir() if p.name.split("-", 1)[1].removesuffix(".txn") not in uuids)
    return transactions, sorted(p.name for p in (root / "data").iterdir() if p.name not in named)


def _two_inserts_of_one_new_key(client: TestClient, _location: str, context: dict[str, str] | None = None) -> list[httpx2.Response]:
    start = threading.Barrier(2)
    answers: list[httpx2.Response] = []

    def insert() -> None:
        start.wait()
        answers.append(_insert(client, 9, context=context))

    threads = [threading.Thread(target=insert) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return answers


@pytest.mark.parametrize(
    ("act", "seeded", "statuses", "ids"),
    [
        pytest.param(lambda c, _l: [_create(c, 5, 5)], False, [400], None, id="fresh-create-repeats-within"),
        pytest.param(lambda c, _l: [_create(c, 5, 5, mode="Overwrite")], True, [400], [1, 2], id="overwrite-repeats-within"),
        # The table exists, so a Create is refused for that before its rows are read.
        pytest.param(lambda c, _l: [_create(c, 5, 5)], True, [409], [1, 2], id="create-over-a-written-table-repeats-within"),
        pytest.param(lambda c, _l: [_insert(c, 5, 5)], True, [400], [1, 2], id="insert-repeats-within"),
        pytest.param(lambda c, _l: [_insert(c, 2, 5)], True, [400], [1, 2], id="insert-repeats-a-held-key"),
        pytest.param(lambda c, _l: [_merge(c, 5, 5)], True, [400], [1, 2], id="merge-source-repeats-within"),
        pytest.param(lambda c, _l: [_merge(c, 1, on=("v",), v="x")], True, [400], [1, 2], id="merge-on-another-column-inserts-a-held-key"),
        pytest.param(lambda c, _l: [_merge(c, 1, on=("id", "v"), v="x")], True, [400], [1, 2], id="merge-on-the-key-and-another-column-inserts-a-held-key"),
        pytest.param(lambda c, _l: [_update(c, "id = 2", "id", "1")], True, [400], [1, 2], id="update-sets-a-held-key"),
        pytest.param(_two_inserts_of_one_new_key, True, [200, 400], [1, 2, 9], id="racing-inserts-land-a-new-key-once"),
        # An insert that names a run is committed another way, which must check the key in a race too.
        pytest.param(
            lambda c, location: _two_inserts_of_one_new_key(
                c, location, {"x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07", "x-rask-job-namespace": "pipelines", "x-rask-job": "nightly"}
            ),
            True,
            [200, 400],
            [1, 2, 9],
            id="racing-inserts-naming-a-run-land-a-new-key-once",
        ),
    ],
)
def test_a_write_repeating_the_primary_key_is_refused_and_the_table_keeps_each_key_once(
    real_ns_client: TestClient, act: Act, seeded: bool, statuses: list[int], ids: list[int] | None
) -> None:
    assert real_ns_client.post("/v1/namespace/lance_catalog$keyed/create", json={}).status_code == 200
    location = ""
    before = None
    if seeded:
        created = _create(real_ns_client, 1, 2)
        assert created.status_code == 200, created.text
        location = str(created.json()["location"])
        before = lance.dataset(location).version

    answers = act(real_ns_client, location)

    assert sorted(a.status_code for a in answers) == statuses, [a.text for a in answers]
    assert all(a.json()["code"] == 13 for a in answers if a.status_code == 400), [a.text for a in answers]
    if ids is None:
        assert real_ns_client.post(f"/v1/table/{TABLE}/exists").status_code == 404
    else:
        assert sorted(lance.dataset(location).to_table()["id"].to_pylist()) == ids
    if before is not None and all(a.status_code >= 400 for a in answers):
        assert lance.dataset(location).version == before, "a refused write still minted a version"
    if seeded and ids is not None:
        assert _files_no_version_names(location) == ([], []), "a refused write left files no version of the table names"


def test_a_merge_inserting_a_held_key_nested_in_a_struct_is_refused(real_ns_client: TestClient) -> None:
    """Lance's merge cannot match on a field inside a struct, so the catalog looks such a key up with a scan."""
    key = pa.field("id", pa.int64(), nullable=False, metadata={"lance-schema:unenforced-primary-key": "true"})
    schema = pa.schema([pa.field("s", pa.struct([key]), nullable=False), pa.field("v", pa.string())])

    def rows(*pairs: tuple[int, str]) -> bytes:
        return encode_arrow_stream(pa.table({"s": [{"id": i} for i, _ in pairs], "v": [v for _, v in pairs]}, schema=schema))

    assert real_ns_client.post("/v1/namespace/lance_catalog$keyed/create", json={}).status_code == 200
    created = real_ns_client.post(f"/v1/table/{TABLE}/create", content=rows((1, "v1"), (2, "v2")), headers=ARROW)
    assert created.status_code == 200, created.text
    location = str(created.json()["location"])
    before = lance.dataset(location).version

    answer = real_ns_client.post(
        f"/v1/table/{TABLE}/merge_insert", params={"on": "v", "when_not_matched_insert_all": "true"}, content=rows((1, "x")), headers=ARROW
    )

    assert (answer.status_code, answer.json().get("code")) == (400, 13), answer.text
    assert lance.dataset(location).version == before
    assert sorted(row["id"] for row in lance.dataset(location).to_table()["s"].to_pylist()) == [1, 2]
