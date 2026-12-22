"""A `mode` or `behavior` the spec does not list for a door is refused 400, and the door does nothing.

Read as the default, a typo would run a write nobody asked for and report success. Lance's `dir` backend ignores both
fields on its namespace operations, so the catalog's own check is the only one there.
"""

from typing import TYPE_CHECKING, Any

import lance
import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, InsertIntoTableRequest, InvalidInputError, connect

from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import insert_into_table
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import BODY_LIMIT, door_table


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient
    from httpx2 import Response

ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}
INVALID_INPUT = 13
UNSUPPORTED = 0


def _id_table(n: int = 3) -> pa.Table:
    return pa.table({"id": pa.array(range(n), pa.int64())})


def _rows(n: int = 3) -> bytes:
    table = _id_table(n)
    return encode_arrow_stream(table)


def _refused(response: Response, value: str) -> dict[str, Any]:
    """Assert a 400 with the spec's InvalidInput code and a detail that names `value`, and return the body."""
    assert response.status_code == 400, f"expected a 400 refusal, got {response.status_code}: {response.text[:400]}"
    body: dict[str, Any] = response.json()
    assert body.get("code") == INVALID_INPUT, f"a malformed mode is InvalidInput (13): {body}"
    assert value in str(body.get("detail")), f"the refusal must name the value it refused: {body.get('detail')!r}"
    return body


def _namespace(client: TestClient, ns_id: str) -> None:
    created = client.post(f"/v1/namespace/{ns_id}/create", json={})
    assert created.status_code == 200, created.text


def _table(client: TestClient, table_id: str) -> None:
    created = client.post(f"/v1/table/{table_id}/create", content=_rows(), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text


def _exists(client: TestClient, kind: str, object_id: str) -> bool:
    status = client.post(f"/v1/{kind}/{object_id}/exists", json={}).status_code
    assert status in (200, 404), f"exists answered {status}, which says nothing about existence"
    return status == 200


def _rows_on(client: TestClient, table_id: str, branch: str | None = None) -> int:
    counted = client.post(f"/v1/table/{table_id}/count_rows", json={"branch": branch} if branch else {})
    assert counted.status_code == 200, counted.text
    return int(counted.text)


def test_a_create_mode_outside_the_vocabulary_is_refused_on_a_taken_id_too(real_ns_client: TestClient) -> None:
    """A 409 would tell the caller the name is taken when the mode was the mistake."""
    _namespace(real_ns_client, "lance_catalog$db")
    _table(real_ns_client, "lance_catalog$db$t")

    _refused(real_ns_client.post("/v1/table/lance_catalog$db$t/create?mode=Overwrit", content=_rows(7), headers=ARROW_STREAM), "Overwrit")

    assert _rows_on(real_ns_client, "lance_catalog$db$t") == 3, "a refused create must leave the existing table's data alone"


def test_a_namespace_create_mode_outside_the_vocabulary_creates_no_namespace(real_ns_client: TestClient) -> None:
    _refused(real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={"mode": "ExistsOk"}), "ExistsOk")

    assert not _exists(real_ns_client, "namespace", "lance_catalog$db"), "a refused create must leave no namespace behind"


@pytest.mark.parametrize(
    ("body", "value"),
    [
        pytest.param({"mode": "PURGE"}, "PURGE", id="mode"),
        pytest.param({"behavior": "Cascde"}, "Cascde", id="behavior"),
    ],
)
def test_a_drop_field_outside_its_vocabulary_drops_nothing(real_ns_client: TestClient, body: dict[str, str], value: str) -> None:
    """`purge` is a query parameter. A caller who sends it as the body's `mode` must not get a recoverable drop reported
    as a purge."""
    _namespace(real_ns_client, "lance_catalog$db")

    _refused(real_ns_client.post("/v1/namespace/lance_catalog$db/drop", json=body), value)

    assert _exists(real_ns_client, "namespace", "lance_catalog$db"), "a refused drop must leave the namespace in place"


@pytest.mark.parametrize(("mode", "status", "code"), [("ExistOk", 400, INVALID_INPUT), ("Overwrite", 406, UNSUPPORTED)])
def test_a_register_mode_the_door_refuses_attaches_nothing(real_ns_client: TestClient, tmp_path: Path, mode: str, status: int, code: int) -> None:
    """`ExistOk` is a mode of the create doors only. `Overwrite` is one of register's, but the catalog does not support
    it: it would detach bytes the catalog does not own from the table that points at them."""
    _namespace(real_ns_client, "lance_catalog$db")
    lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}), str(tmp_path / "ext"), data_storage_version="2.2", enable_stable_row_ids=True)

    response = real_ns_client.post("/v1/table/lance_catalog$db$r/register", json={"location": "ext", "mode": mode})

    assert (response.status_code, response.json().get("code")) == (status, code), response.text
    assert mode in str(response.json().get("detail")), response.text

    assert not _exists(real_ns_client, "table", "lance_catalog$db$r"), "a refused register must attach nothing"


@pytest.mark.parametrize("branch", [None, "work"], ids=["main", "branch"])
@pytest.mark.parametrize("mode", ["create"])
def test_an_insert_mode_outside_the_vocabulary_is_refused_on_both_arms(real_ns_client: TestClient, mode: str, branch: str | None) -> None:
    """An insert into main and one into a branch reach different code in Lance. `create` is a write mode of pylance's and
    not of the spec's."""
    _namespace(real_ns_client, "lance_catalog$db")
    _table(real_ns_client, "lance_catalog$db$t")
    if branch is not None:
        made = real_ns_client.post("/v1/table/lance_catalog$db$t/branches/create", json={"name": branch})
        assert made.status_code == 200, made.text
    query = f"&branch={branch}" if branch else ""

    _refused(real_ns_client.post(f"/v1/table/lance_catalog$db$t/insert?mode={mode}{query}", content=_rows(5), headers=ARROW_STREAM), mode)

    assert _rows_on(real_ns_client, "lance_catalog$db$t", branch) == 3, "a refused insert must write no rows"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param("/v1/table/lance_catalog$ghost$t/create?mode=Overwrit", "Overwrit", id="create-under-a-missing-namespace"),
        pytest.param("/v1/table/lance_catalog$db$ghost/insert?mode=Appnd", "Appnd", id="insert-into-a-missing-table"),
    ],
)
def test_the_refusal_is_a_shape_answer_ahead_of_every_lookup(real_ns_client: TestClient, path: str, value: str) -> None:
    """The table or its namespace does not exist, and the caller is told about the mode, not answered 404."""
    _namespace(real_ns_client, "lance_catalog$db")

    _refused(real_ns_client.post(path, content=_rows(), headers=ARROW_STREAM), value)


@pytest.mark.parametrize("branch", ["work"], ids=["branch"])
def test_the_data_plane_refuses_it_without_the_door(tmp_path: Path, branch: str | None, catalog_pool: Database) -> None:
    """`insert_into_table` checks the mode itself, since pylance raises a bare `ValueError` for an unknown one and the
    caller would get a 500."""
    ns = connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(ns, StorageOptions(), ["db", "t"], table=_id_table(), root=str(tmp_path / "data"), mode="create")
    table = door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), ["db", "t"], database=catalog_pool)
    if branch is not None:
        table.open(StorageOptions()).create_branch(branch, None)

    with pytest.raises(InvalidInputError):
        insert_into_table(
            table,
            StorageOptions(),
            InsertIntoTableRequest(id=["db", "t"], mode="Appnd", branch=branch),
            data=_rows(5),
            max_bytes=BODY_LIMIT,
            transaction_properties={},
        )

    assert table.open(StorageOptions(), branch=branch).count_rows() == 3, "a refused insert must write no rows"
