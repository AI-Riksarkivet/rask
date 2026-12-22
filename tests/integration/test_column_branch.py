"""A column change or a restore that names a branch changes that branch and leaves main alone.

A change made on main by mistake would answer 200 as well, so both are read back from disk with pylance.
"""

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}


def _location(client: TestClient) -> str:
    described = client.post("/v1/table/lance_catalog$b1$t/describe", json={})
    assert described.status_code == 200, described.text
    return described.json()["table_uri"]


def _names(location: str, branch: str | None = None) -> list[str]:
    """The column names on disk, of main when `branch` is `None`."""
    dataset = lance.dataset(location)
    if branch is not None:
        dataset = dataset.checkout_version((branch, None))
    return list(dataset.schema.names)


@pytest.fixture
def branched(real_ns_client: TestClient) -> tuple[TestClient, str]:
    """A client with the table `b1$t`, which has a branch `dev`, and the table's location."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$b1/create", json={}).status_code == 200
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "v": ["a", "b", "c"]})
    created = real_ns_client.post("/v1/table/lance_catalog$b1$t/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    branch = real_ns_client.post("/v1/table/lance_catalog$b1$t/branches/create", json={"name": "dev"})
    assert branch.status_code == 200, branch.text
    return real_ns_client, _location(real_ns_client)


def test_add_columns_on_a_branch_lands_on_the_branch_and_not_on_main(branched: tuple[TestClient, str]) -> None:
    client, location = branched
    r = client.post("/v1/table/lance_catalog$b1$t/add_columns", json={"branch": "dev", "new_columns": [{"name": "on_dev", "expression": "id + 1"}]})
    assert r.status_code == 200, r.text

    assert "on_dev" in _names(location, "dev")
    assert "on_dev" not in _names(location), "the write landed on main — branch was ignored"
    # The version must be the branch's, 2, and main is at 1.
    assert r.json()["version"] == 2, r.text
    assert lance.dataset(location).version == 1


def test_alter_and_drop_on_a_branch_leave_main_alone(branched: tuple[TestClient, str]) -> None:
    client, location = branched
    added = client.post("/v1/table/lance_catalog$b1$t/add_columns", json={"branch": "dev", "new_columns": [{"name": "tmp", "expression": "id + 1"}]})
    assert added.status_code == 200, added.text

    renamed = client.post("/v1/table/lance_catalog$b1$t/alter_columns", json={"branch": "dev", "alterations": [{"path": "tmp", "rename": "kept"}]})
    assert renamed.status_code == 200, renamed.text
    assert "kept" in _names(location, "dev")

    dropped = client.post("/v1/table/lance_catalog$b1$t/drop_columns", json={"branch": "dev", "columns": ["v"]})
    assert dropped.status_code == 200, dropped.text
    assert _names(location, "dev") == ["id", "kept"]
    assert _names(location) == ["id", "v"], "main was modified by a branch-targeted op"


def test_field_metadata_on_a_branch_stays_on_the_branch(branched: tuple[TestClient, str]) -> None:
    client, location = branched
    r = client.post("/v1/table/lance_catalog$b1$t/update_field_metadata", json={"branch": "dev", "updates": [{"path": "id", "metadata": {"unit": "count"}}]})
    assert r.status_code == 200, r.text

    dev = {f.name: f.metadata for f in lance.dataset(location).checkout_version(("dev", None)).schema}
    main = {f.name: f.metadata for f in lance.dataset(location).schema}
    assert dev["id"] == {b"unit": b"count"}, dev
    assert not main["id"], main


def test_an_unknown_branch_is_a_404_naming_the_branch(branched: tuple[TestClient, str]) -> None:
    """pylance reports a missing branch by its path in the store, which must not reach a caller."""
    client, location = branched
    r = client.post("/v1/table/lance_catalog$b1$t/add_columns", json={"branch": "nope", "new_columns": [{"name": "x", "expression": "id + 1"}]})
    assert r.status_code == 404, r.text
    body = r.json()
    assert body["code"] == 22, body  # TABLE_BRANCH_NOT_FOUND
    assert "nope" in str(body["detail"]), body
    assert "/tree/" not in str(body["detail"]), body  # no storage path in a client-facing message
    assert _names(location) == ["id", "v"], "a rejected branch write still touched main"


def test_restore_on_a_branch_rewinds_the_branch_and_stamps_its_lineage(branched: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The event of the restore must name the branch's new version. One read from main would name a commit main never
    had."""
    client, location = branched
    deleted = client.post("/v1/table/lance_catalog$b1$t/delete", json={"branch": "dev", "predicate": "id = 1"})
    assert deleted.status_code == 200, deleted.text
    captured: dict[str, object] = {}

    async def _capture(_emitter: object, _segments: object, **kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("catalog.api.lineage_deps.emit_write_event", _capture)

    r = client.post("/v1/table/lance_catalog$b1$t/restore", json={"branch": "dev", "version": 1})
    assert r.status_code == 200, r.text

    dev = lance.dataset(location).checkout_version(("dev", None))
    assert (dev.version, dev.count_rows()) == (3, 3)
    assert lance.dataset(location).version == 1
    assert (captured["operation"], captured["branch"], captured["version"]) == ("restore_table", "dev", 3), captured


def test_omitting_branch_still_writes_main(branched: tuple[TestClient, str]) -> None:
    client, location = branched
    r = client.post("/v1/table/lance_catalog$b1$t/add_columns", json={"new_columns": [{"name": "on_main", "expression": "id * 2"}]})
    assert r.status_code == 200, r.text
    assert "on_main" in _names(location)
    assert "on_main" not in _names(location, "dev")
    assert r.json()["version"] == 2, r.text
