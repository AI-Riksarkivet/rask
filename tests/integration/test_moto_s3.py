"""Tables on S3 through the catalog: create, write, read, describe, drop, undrop and register.

S3 is a moto server. pylance reads and writes it itself, so what a drop leaves behind can be listed from the bucket.
"""

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import lance
import pyarrow as pa
import pyarrow.ipc as ipc
import pytest
from fastapi.testclient import TestClient
from lance_namespace import InvalidInputError, ServiceUnavailableError
from pydantic import SecretStr

from catalog.services.tables import creation
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path, normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.integration import residue_task
from tests.postgres_server import PostgresDatabase


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
BUCKET = "lance-moto"


@pytest.fixture(scope="module")
def moto_endpoint(moto_url: str) -> str:
    """The shared moto server, holding this module's bucket."""
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=BUCKET)
    return moto_url


def _client(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch, **extra: str) -> Iterator[TestClient]:
    """The catalog on moto. `extra` adds or replaces environment variables before the settings are read."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{BUCKET}",
        "LANCE_S3_ENDPOINT": moto_endpoint,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        **extra,
    }.items():
        monkeypatch.setenv(key, value)

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@pytest.fixture
def moto_client(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    yield from _client(moto_endpoint, monkeypatch)


@pytest.fixture
def moto_client_recoverable(moto_endpoint: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """`moto_client` with a trash: a dropped table can be undropped for seven days. `moto_client` destroys at once."""
    yield from _client(moto_endpoint, monkeypatch, LANCE_TRASH_GRACE_DAYS="7")


def test_catalog_roundtrip_on_moto_s3(moto_client: TestClient) -> None:
    assert moto_client.post("/v1/namespace/lance_catalog$m1/create", json={}).status_code == 200

    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "name": ["a", "b", "c"]})
    created = moto_client.post("/v1/table/lance_catalog$m1$t/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    assert created.json()["location"].startswith(f"s3://{BUCKET}/")

    assert (
        moto_client.post(
            "/v1/table/lance_catalog$m1$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([4], pa.int64()), "name": ["d"]})),
            headers=ARROW,
        ).status_code
        == 200
    )
    assert int(moto_client.post("/v1/table/lance_catalog$m1$t/count_rows", json={}).text) == 4

    query = moto_client.post("/v1/table/lance_catalog$m1$t/query", json={"k": 10, "filter": "id >= 2", "vector": {}})
    assert query.headers["content-type"].startswith("application/vnd.apache.arrow.file")
    assert ipc.open_file(pa.BufferReader(query.content)).read_all().num_rows == 3


def _create(client: TestClient, ident: str, rows: pa.Table, query: str = "") -> Any:
    """Create a table, and its namespace first when it is missing."""
    namespace = ident.rsplit("$", 1)[0]
    made = client.post(f"/v1/namespace/{namespace}/create", json={})
    assert made.status_code in {200, 409}, made.text
    return client.post(f"/v1/table/{ident}/create{query}", content=encode_arrow_stream(rows), headers=ARROW)


def _uuid(client: TestClient, ident: str) -> str:
    """The uuid the catalog gave the table."""
    described = client.post(f"/v1/table/{ident}/describe", json={})
    assert described.status_code == 200, described.text
    properties = described.json().get("properties") or {}
    assert UUID_PROPERTY in properties, f"{ident} answers no uuid: {properties}"
    return str(properties[UUID_PROPERTY])


def test_create_compensates_when_the_owner_grant_fails(moto_client: TestClient) -> None:
    """No table may be left. One without an owner would refuse the retry as already existing, and nobody could drop it."""
    from lance_namespace import ServiceUnavailableError

    from catalog.api.authz import object_grants

    async def failing_seed(*_a: object, **_kw: object) -> None:
        raise ServiceUnavailableError("fga down mid-create")  # what an OpenFGA outage is raised as

    rows = pa.table({"id": pa.array([1], pa.int64())})
    # The namespace is made before the outage, because its create grants an owner too.
    assert moto_client.post("/v1/namespace/lance_catalog$comp/create", json={}).status_code == 200
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(object_grants, "seed_ownership", failing_seed)
        failed = moto_client.post("/v1/table/lance_catalog$comp$t/create", content=encode_arrow_stream(rows), headers=ARROW)
    assert failed.status_code == 503, failed.text
    assert moto_client.post("/v1/table/lance_catalog$comp$t/describe", json={}).status_code == 404
    retried = _create(moto_client, "lance_catalog$comp$t", rows)
    assert retried.status_code == 200, retried.text


def _failing_seed_ctx(mp: pytest.MonkeyPatch) -> None:
    """Fail every grant as an OpenFGA outage does.

    `seed_ownership` is patched and not `seed_before_write` around it, which cleans up after the failure and is under test.
    """
    from lance_namespace import ServiceUnavailableError

    async def failing_seed(*_a: object, **_kw: object) -> None:
        raise ServiceUnavailableError("fga down mid-create")

    from catalog.api.authz import object_grants

    mp.setattr(object_grants, "seed_ownership", failing_seed)


def test_declare_converges_after_a_failed_grant(moto_client: TestClient) -> None:
    """A declared table without an owner would block its name: nobody could see it, drop it or declare it again."""
    assert moto_client.post("/v1/namespace/lance_catalog$f3d/create", json={}).status_code == 200
    with pytest.MonkeyPatch.context() as mp:
        _failing_seed_ctx(mp)
        failed = moto_client.post("/v1/table/lance_catalog$f3d$t/declare", json={})
    assert failed.status_code == 503, failed.text
    assert moto_client.post("/v1/table/lance_catalog$f3d$t/describe", json={}).status_code == 404
    assert moto_client.post("/v1/table/lance_catalog$f3d$t/declare", json={}).status_code == 200


def test_undrop_restores_the_table_under_its_uuid_and_grants_the_undropper_nothing(moto_client_recoverable: TestClient) -> None:
    """Anna drops a table and Bob undrops it. Anna's grants were kept, and Bob must not become an owner.

    OpenFGA is off here and would hold no grant either way, so the test looks for the attempt to write one.
    """
    from catalog.api.authz import object_grants

    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$f3u/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$f3u$t", rows).status_code == 200
    minted = _uuid(moto_client_recoverable, "lance_catalog$f3u$t")
    assert moto_client_recoverable.post("/v1/table/lance_catalog$f3u$t/drop", json={}).status_code == 200

    seeded: list[object] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(object_grants, "seed_ownership", lambda *a, **kw: seeded.append(kw or a))  # noqa: ARG005
        recovered = moto_client_recoverable.post("/management/v1/table/lance_catalog$f3u$t/undrop", json={})

    assert recovered.status_code == 200, recovered.text
    assert seeded == [], "undrop granted ownership to the caller — it is a restore, not a claim"
    assert int(moto_client_recoverable.post("/v1/table/lance_catalog$f3u$t/count_rows", json={}).text) == 1
    assert _uuid(moto_client_recoverable, "lance_catalog$f3u$t") == minted, "the undropped table answers another uuid"


def test_an_undrop_that_ended_before_its_row_was_deleted_is_finished_by_its_retry(
    moto_client_recoverable: TestClient, catalog_database: PostgresDatabase
) -> None:
    """The undrop stops after it gave the table its name back and before its row says so.

    Reads are refused until somebody retries, once the first undrop's lease has passed. The retry must not take the
    table's own name for one that somebody else holds.
    """
    from catalog.services import trashing

    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$f3c/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$f3c$t", rows).status_code == 200
    table = moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/describe", json={}).json()["properties"][UUID_PROPERTY]
    assert moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/drop", json={}).status_code == 200

    with pytest.MonkeyPatch.context() as mp:

        def _die(*_a: object, **_kw: object) -> None:
            raise OSError("ended before the row was deleted")

        mp.setattr(trashing, "confirm_undrop", _die)
        with pytest.raises(OSError, match="ended before the row was deleted"):
            moto_client_recoverable.post("/management/v1/table/lance_catalog$f3c$t/undrop", json={})

    unfinished = moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/count_rows", json={})
    assert (unfinished.status_code, unfinished.json()["title"]) == (409, "TableChangedError"), unfinished.text

    seeding.age_trash(catalog_database.url, table, by=timedelta(hours=1))
    retried = moto_client_recoverable.post("/management/v1/table/lance_catalog$f3c$t/undrop", json={})
    assert retried.status_code == 200, retried.text
    assert moto_client_recoverable.get("/management/v1/table/lance_catalog$f3c$t/tasks").json() == {"trash": []}, "the row still says dropped"
    assert int(moto_client_recoverable.post("/v1/table/lance_catalog$f3c$t/count_rows", json={}).text) == 1


def test_register_undo_deregisters_and_never_deletes_the_bytes(moto_client: TestClient, moto_endpoint: str) -> None:
    """A register that fails is undone with a deregister. A drop would delete data that was there before the call."""
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
    assert moto_client.post("/v1/namespace/lance_catalog$f3r/create", json={}).status_code == 200
    relative = f"f3r-outside/{uuid.uuid4().hex[:8]}"
    options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)

    with pytest.MonkeyPatch.context() as mp:
        _failing_seed_ctx(mp)
        failed = moto_client.post("/v1/table/lance_catalog$f3r$copy/register", json={"location": relative})
    assert failed.status_code == 503, failed.text
    assert moto_client.post("/v1/table/lance_catalog$f3r$copy/describe", json={}).status_code == 404
    assert moto_client.post("/v1/table/lance_catalog$f3r$copy/register", json={"location": relative}).status_code == 200
    assert int(moto_client.post("/v1/table/lance_catalog$f3r$copy/count_rows", json={}).text) == 3


def test_describe_at_tag_resolves_via_the_catalog(moto_client: TestClient) -> None:
    """Lance's directory backend ignores the tag in a describe and answers the latest version (pylance 8).

    The catalog therefore looks the tag up itself. The spec allows a tag or a version, and not both.
    """
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$dtag$t", rows).status_code == 200
    assert (
        moto_client.post(
            "/v1/table/lance_catalog$dtag$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([2], pa.int64())})),
            headers=ARROW,
        ).status_code
        == 200
    )
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/tags/create", json={"tag": "stable", "version": 1}).status_code == 200
    # Each branch counts its own versions. Version 2 of `work` holds [1, 3], and version 2 of main holds [1, 2].
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/branches/create", json={"name": "work", "from_version": 1}).status_code == 200
    on_work = encode_arrow_stream(pa.table({"id": pa.array([3], pa.int64())}))
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/insert?branch=work", content=on_work, headers=ARROW).status_code == 200
    assert moto_client.post("/v1/table/lance_catalog$dtag$t/tags/create", json={"tag": "keep", "version": 2, "branch": "work"}).status_code == 200

    tagged = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?load_detailed_metadata=true", json={"tag": "stable"})
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["version"] == 1
    latest = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?load_detailed_metadata=true", json={})
    assert latest.json()["version"] == 2

    # The answer has no field for a branch, so a caller would take version 2 of `work` for version 2 of main.
    on_branch = moto_client.post("/v1/table/lance_catalog$dtag$t/describe?load_detailed_metadata=true", json={"tag": "keep"})
    assert on_branch.status_code == 406, on_branch.text
    assert on_branch.json()["code"] == 0
    assert "tag 'keep' names version 2 of branch 'work'" in on_branch.json()["detail"]

    missing = moto_client.post("/v1/table/lance_catalog$dtag$t/describe", json={"tag": "nope"})
    assert missing.status_code == 404, missing.text
    both = moto_client.post("/v1/table/lance_catalog$dtag$t/describe", json={"tag": "stable", "version": 2})
    assert both.status_code == 400, both.text


def test_describe_honours_a_version_pin_sent_in_the_spec_body(moto_client: TestClient) -> None:
    """Stock clients send the version or tag in the body. Ignoring it would answer the latest version without an error."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$dbody$t", rows).status_code == 200
    assert (
        moto_client.post(
            "/v1/table/lance_catalog$dbody$t/insert?mode=append",
            content=encode_arrow_stream(pa.table({"id": pa.array([2], pa.int64())})),
            headers=ARROW,
        ).status_code
        == 200
    )
    assert moto_client.post("/v1/table/lance_catalog$dbody$t/tags/create", json={"tag": "stable", "version": 1}).status_code == 200

    pinned = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"version": 1, "load_detailed_metadata": True})
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["version"] == 1

    tagged = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"tag": "stable", "load_detailed_metadata": True})
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["version"] == 1
    latest = moto_client.post("/v1/table/lance_catalog$dbody$t/describe", json={"load_detailed_metadata": True})
    assert latest.json()["version"] == 2


@pytest.mark.parametrize(
    ("door", "post"),
    [
        ("arrow-create", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW)),
        ("declare", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/declare", json={"schema": {"fields": []}})),
        ("register", lambda c: c.post("/v1/table/lance_catalog$ghostns$t9/register", json={"location": "nope.lance"})),
    ],
)
def test_no_create_door_admits_a_table_whose_namespace_does_not_exist(moto_client: TestClient, door: str, post: Any) -> None:
    """Each door checks for the namespace on its own, so each has a case."""
    refused = post(moto_client)
    assert refused.status_code == 404, f"{door} admitted a parentless table: {refused.text}"
    assert "ghostns" in refused.text, f"{door}'s refusal does not name the missing namespace"
    assert moto_client.post("/v1/table/lance_catalog$ghostns$t9/describe", json={}).status_code == 404


def test_the_rename_destination_must_have_a_real_namespace_too(moto_client: TestClient) -> None:
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$rn$t", rows).status_code == 200

    moved = moto_client.post("/v1/table/lance_catalog$rn$t/rename", json={"new_table_name": "t", "new_namespace_id": ["lance_catalog", "ghostdest"]})
    assert moved.status_code == 404, moved.text
    assert "ghostdest" in moved.text
    assert moto_client.post("/v1/table/lance_catalog$rn$t/describe", json={}).status_code == 200, "the source was lost"


def test_a_destructive_drop_frees_the_id_for_a_new_table_under_a_new_uuid(moto_client: TestClient) -> None:
    """Grants are held on the uuid, so a new table of the same name must not take over the dropped one's."""
    rows = pa.table({"id": pa.array([1], pa.int64())})
    assert _create(moto_client, "lance_catalog$nobleed$t", rows).status_code == 200
    dropped = _uuid(moto_client, "lance_catalog$nobleed$t")
    assert moto_client.post("/v1/table/lance_catalog$nobleed$t/drop", json={}).status_code == 200
    assert _create(moto_client, "lance_catalog$nobleed$t", rows).status_code == 200
    assert _uuid(moto_client, "lance_catalog$nobleed$t") != dropped, "the re-created table answers the dropped table's uuid"


def _objects_under(moto_endpoint: str, key: str) -> list[str]:
    """Every object in the bucket under `key/`, directory markers included."""
    s3 = boto3.client("s3", endpoint_url=moto_endpoint, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{key}/")
    return [entry["Key"] for page in pages for entry in page.get("Contents", [])]


def _destroy_by_table_door(client: TestClient, namespace: str, table: str) -> Any:
    return client.post(f"/v1/table/{namespace}${table}/drop?purge=true", json={})


def _destroy_by_namespace_cascade(client: TestClient, namespace: str, _table: str) -> Any:
    return client.post(f"/v1/namespace/{namespace}/drop?purge=true", json={"behavior": "Cascade"})


def _a_write_that_fails_before_its_manifest(table: pa.Table, uri: str, so: StorageOptions, **_writing: object) -> lance.LanceDataset:
    """A create that fails after its data files are written.

    It fails as the caller's mistake, a 400. After a server fault the catalog would hold the table until a lease has
    passed, and the trash task would wait for that.
    """
    lance.fragment.write_fragments(table, uri, storage_options=so.in_clear(), data_storage_version="2.2")
    raise InvalidInputError("a later batch does not encode")


@pytest.mark.parametrize(
    "destroy", [pytest.param(_destroy_by_table_door, id="table-drop"), pytest.param(_destroy_by_namespace_cascade, id="namespace-cascade")]
)
@pytest.mark.parametrize("shape", ["nested", "non-ascii", "declared", "half-written"])
def test_a_destructive_drop_deletes_no_dataset_in_the_request_and_its_trash_task_leaves_no_byte(  # noqa: PLR0913 — the case and what it reads
    moto_client: TestClient,
    moto_endpoint: str,
    destroy: Callable[[TestClient, str, str], Any],
    shape: str,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drop answers at once and leaves the files to a task of maintenance, which must then leave nothing behind.

    Lance's own drop would miss files at a nested location or under a name with letters outside ASCII. A declared table
    has only a marker file, which goes with the drop. A half-written one has data files and no version.
    """
    prefix = uuid.uuid4().hex[:8]
    namespace = f"lance_catalog$destroyed{prefix}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    if shape in {"declared", "half-written"}:
        made = moto_client.post(f"/v1/table/{namespace}$t/declare", json={})
        if shape == "half-written":
            with monkeypatch.context() as failing:
                failing.setattr(creation, "_write_blob", _a_write_that_fails_before_its_manifest)
                written = _create(moto_client, f"{namespace}$t", pa.table({"id": pa.array([1, 2], pa.int64())}))
            assert written.status_code == 400, written.text
    else:
        relative = f"{prefix}-outside/held" if shape == "nested" else f"{prefix}-räksmörgås"
        options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
        lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
        made = moto_client.post(f"/v1/table/{namespace}$t/register", json={"location": relative})
    assert made.status_code == 200, made.text
    described = moto_client.post(f"/v1/table/{namespace}$t/describe", json={})
    assert described.status_code == 200, described.text
    location = str(described.json()["location"])
    stored, spelled = decoded_path(location).partition("/")[2], normalise(location).partition("/")[2]
    held = _objects_under(moto_endpoint, stored)
    assert held, f"nothing was written at {stored}, so the drop would prove nothing"
    table_uuid = _uuid(moto_client, f"{namespace}$t")

    dropped = destroy(moto_client, namespace, "t")

    assert dropped.status_code == 200, dropped.text
    # Only the table's own drop answers an id to follow the deletion by.
    tracked = f"{namespace}$t${table_uuid}" if shape != "declared" and destroy is _destroy_by_table_door else None
    assert (_objects_under(moto_endpoint, stored), dropped.json().get("transaction_id")) == ([] if shape == "declared" else held, tracked)
    if shape != "declared":
        residue_task.reclaim(moto_client, maintenance_database, catalog_database.url, table_uuid, residue_task.settings_on(moto_endpoint, BUCKET))
    assert {path: _objects_under(moto_endpoint, path) for path in {stored, spelled}} == {path: [] for path in {stored, spelled}}, "the drop left bytes"
    assert moto_client.post(f"/v1/table/{namespace}$t/describe", json={}).status_code == 404


def test_a_destructive_drop_keeps_the_bytes_held_until_the_purge(moto_client: TestClient, moto_endpoint: str, catalog_database: PostgresDatabase) -> None:
    """Until the files are deleted, nobody may register them as a table of their own and nobody may undrop the table."""
    prefix = uuid.uuid4().hex[:8]
    namespace = f"lance_catalog$residue{prefix}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    relative = f"{prefix}-residue/held"
    options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    registered = moto_client.post(f"/v1/table/{namespace}$t/register", json={"location": relative})
    assert registered.status_code == 200, registered.text
    table_uuid = _uuid(moto_client, f"{namespace}$t")
    location = str(moto_client.post(f"/v1/table/{namespace}$t/describe", json={}).json()["location"])
    stored = decoded_path(location).partition("/")[2]

    dropped = moto_client.post(f"/v1/table/{namespace}$t/drop?purge=true", json={})

    assert dropped.status_code == 200, dropped.text
    assert _objects_under(moto_endpoint, stored), "the request deleted the bytes, so the residue would prove nothing"
    record = seeding.read_trash(catalog_database.url, table_uuid)
    assert record is not None and record["residue"] and decoded_path(record["location"]) == decoded_path(location), record
    held = "equals, contains or sits under another table's location"
    adopted = moto_client.post(f"/v1/table/{namespace}$adopter/register", json={"location": relative})
    assert adopted.status_code == 400 and held in adopted.json()["detail"], f"a register adopted the residue's bytes: {adopted.text}"
    undropped = moto_client.post(f"/management/v1/table/{namespace}$t/undrop", json={})
    assert undropped.status_code == 409, undropped.text
    assert "a destructive drop left its bytes for the purge" in undropped.json()["detail"], undropped.text


def test_a_destructive_drop_of_a_registered_place_holding_no_dataset_is_refused_and_deletes_nothing(moto_client: TestClient, moto_endpoint: str) -> None:
    """The caller chose the location. With no Lance versions there, the files in it may be somebody else's."""
    prefix = uuid.uuid4().hex[:8]
    table, relative = f"lance_catalog$foreign{prefix}$t", f"{prefix}-foreign/held"
    assert moto_client.post(f"/v1/namespace/lance_catalog$foreign{prefix}/create", json={}).status_code == 200
    options = lance_storage_options(moto_endpoint, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    lance.write_dataset(rows, f"s3://{BUCKET}/{relative}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    assert moto_client.post(f"/v1/table/{table}/register", json={"location": relative}).status_code == 200
    s3 = boto3.client("s3", endpoint_url=moto_endpoint, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    for manifest in _objects_under(moto_endpoint, f"{relative}/_versions"):
        s3.delete_object(Bucket=BUCKET, Key=manifest)
    held = _objects_under(moto_endpoint, relative)

    dropped = moto_client.post(f"/v1/table/{table}/drop?purge=true", json={})

    assert held, "nothing was left at the location, so the drop would prove nothing"
    assert (dropped.status_code, dropped.json().get("code")) == (409, 19), dropped.text
    assert _objects_under(moto_endpoint, relative) == held
    assert _uuid(moto_client, table), "the refused drop took the name"


def test_a_trash_task_the_purge_refuses_holds_itself_for_a_wait_that_doubles(
    moto_client: TestClient, moto_endpoint: str, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """Nothing else deletes what a drop left, so a refused task must come back.

    It is refused here because maintenance is set up for another bucket than the table's.
    """
    namespace = f"lance_catalog$waiting{uuid.uuid4().hex[:8]}"
    assert moto_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    created = moto_client.post(f"/v1/table/{namespace}$t/create", content=encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())})), headers=ARROW)
    assert created.status_code == 200, created.text
    table_uuid = _uuid(moto_client, f"{namespace}$t")
    assert moto_client.post(f"/v1/table/{namespace}$t/drop?purge=true", json={}).status_code == 200
    elsewhere = residue_task.settings_on(moto_endpoint, f"elsewhere-{uuid.uuid4().hex[:8]}", control_root=f"s3://{BUCKET}")
    waits = []

    for _ in range(2):
        asked = datetime.now(UTC)
        held = residue_task.run_once(moto_client, maintenance_database, table_uuid, elsewhere).held
        waits.append([round((at - asked).total_seconds() / elsewhere.retry_seconds) for _, at in held])

    record = seeding.read_trash(catalog_database.url, table_uuid)
    assert (waits, record is not None and record["residue"]) == ([[1], [2]], True), (waits, record)


def test_a_drop_whose_base_record_the_database_does_not_answer_drops_nothing_and_answers_503(moto_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The base record lists the other places the table may read files from. The drop reads it before it changes anything."""
    from lakehouse.records import data_directories

    rows = pa.table({"id": pa.array([1], pa.int64())})
    table = f"lance_catalog$baseread{uuid.uuid4().hex[:8]}$t"
    assert _create(moto_client, table, rows).status_code == 200

    def _unanswered(_database: Any, _location: str) -> Any:
        raise ServiceUnavailableError("the catalog's database did not answer")

    monkeypatch.setattr(data_directories, "read_base_record", _unanswered)

    dropped = moto_client.post(f"/v1/table/{table}/drop?purge=true", json={})

    monkeypatch.undo()
    assert (dropped.status_code, dropped.json()["code"]) == (503, 17), dropped.text
    assert moto_client.post(f"/v1/table/{table}/describe", json={}).status_code == 200, "a drop that could not read its base record dropped the table"


def test_an_expired_drop_does_not_undrop_while_its_bytes_await_the_purge(moto_client_recoverable: TestClient, catalog_database: PostgresDatabase) -> None:
    """The deadline ends the time to undrop, even while the files are still there (ADR 0146)."""
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    assert moto_client_recoverable.post("/v1/namespace/lance_catalog$exp/create", json={}).status_code == 200
    assert _create(moto_client_recoverable, "lance_catalog$exp$t", rows).status_code == 200
    dropped = _uuid(moto_client_recoverable, "lance_catalog$exp$t")
    assert moto_client_recoverable.post("/v1/table/lance_catalog$exp$t/drop", json={}).status_code == 200

    live = moto_client_recoverable.get("/management/v1/table/lance_catalog$exp$t/tasks").json()["trash"]
    seeding.age_trash(catalog_database.url, dropped, by=timedelta(days=30))
    tasks = moto_client_recoverable.get("/management/v1/table/lance_catalog$exp$t/tasks").json()["trash"]

    assert [(entry["uuid"], entry["expired"]) for entry in (*live, *tasks)] == [(dropped, False), (dropped, True)]
    undropped = moto_client_recoverable.post("/management/v1/table/lance_catalog$exp$t/undrop", json={})
    assert undropped.status_code == 409, undropped.text
    assert "grace period ended" in undropped.json()["detail"], undropped.text
    assert moto_client_recoverable.post("/v1/table/lance_catalog$exp$t/describe", json={}).status_code == 404
