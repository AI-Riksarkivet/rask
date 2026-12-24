"""A table may point at blobs outside its own location only under a base its creator asked for, and no credential covers it.

The bucket's `models/` prefix holds somebody else's object. The configuration approves that prefix, and a table that did
not ask for it must reach nothing there.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import boto3
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance.blob import Blob, blob_array
from pydantic import SecretStr

from catalog.core.blobs import EXTERNAL_KIND
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.store_session import IssuedSession, WebIdentity


_INVALID_INPUT = 13
_INVALID_TABLE_STATE = 19


class _Estate:
    def __init__(self, url: str, client: TestClient, bucket: str, corpus: str) -> None:
        self.client = client
        self.bucket = bucket
        self.corpus = corpus
        #: The estate's key stands in for vended write credentials.
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        self.victim = f"s3://{bucket}/models/victim/tok/weights.bin"
        self.policies: list[dict[str, Any]] = []
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def create(self, table: str, rows: pa.Table, external_blob_base: str | None) -> Any:  # noqa: ANN401 — the httpx response
        return self.client.post(
            f"/v1/table/{quote(table, safe='$')}/create",
            content=encode_arrow_stream(rows),
            params={"external_blob_base": external_blob_base} if external_blob_base else None,
            headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE},
        )

    def capture(self, _identity: WebIdentity, *, session_name: str, duration_seconds: int, policy: str | None = None) -> IssuedSession:
        self.policies.append(json.loads(str(policy)))
        return IssuedSession(
            key_pair=S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK"), session_token=SecretStr("ST")),
            expiration=datetime(2030, 1, 1, tzinfo=UTC),
        )


@pytest.fixture
def estate(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Estate]:
    bucket, corpus = f"tables-{uuid.uuid4().hex[:10]}", f"corpus-{uuid.uuid4().hex[:10]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for name in (bucket, corpus):
        s3.create_bucket(Bucket=name)
    s3.put_object(Bucket=bucket, Key="models/victim/tok/weights.bin", Body=b"VICTIM-WEIGHTS")
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_VENDING_MODE": "web_identity",
        "LANCE_S3_STS_ENDPOINT": moto_url,
        "LANCE_S3_ASSUME_ROLE_ARN": "arn:aws:iam::000000000000:role/lance-vend",
        # Each approved base names its warehouses. `rented/` is approved for another one.
        "LANCE_EXTERNAL_BLOB_BASES": json.dumps(
            {
                f"s3://{bucket}/models/": ["lance_catalog"],
                f"s3://{corpus}/media/": ["lance_catalog"],
                f"s3://{corpus}/rented/": ["another-tenants-warehouse"],
                f"s3://{bucket}/leased/": ["another-tenants-warehouse"],
            }
        ),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        made = _Estate(moto_url, client, bucket, corpus)
        app.state.vendor._exchange = made.capture  # noqa: SLF001 — the injection point the lifespan's vendor does not expose
        yield made
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "requested",
    [
        pytest.param(None, id="a-plain-create"),
        # The credential does not cover the base, whose blobs the blob door serves, and is still handed out.
        pytest.param("s3://{corpus}/media/pages/", id="a-create-naming-an-approved-external-base"),
    ],
)
def test_a_create_is_vended_nothing_outside_its_table_prefix(estate: _Estate, requested: str | None) -> None:
    rows = pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([b"inline-bytes"])})
    created = estate.create("lance_catalog$db$plain", rows, requested.format(corpus=estate.corpus) if requested else None)
    assert created.status_code == 200, created.text
    prefix = str(created.json()["location"]).removeprefix(f"s3://{estate.bucket}/").rstrip("/")

    vended = estate.client.post("/management/v1/table/lance_catalog$db$plain/credentials", params={"tier": "read"})

    assert vended.status_code == 200, vended.text
    assert vended.json()["mode"] == "direct", vended.text
    [policy] = estate.policies
    granted = [
        (statement["Action"], statement["Resource"], statement.get("Condition", {}).get("StringLike", {}).get("s3:prefix")) for statement in policy["Statement"]
    ]
    assert granted == [
        (["s3:ListBucket"], f"arn:aws:s3:::{estate.bucket}", [f"{prefix}/*"]),
        (["s3:GetObject"], f"arn:aws:s3:::{estate.bucket}/{prefix}/*", None),
    ]


@pytest.mark.parametrize(
    ("requested", "refusal"),
    [
        pytest.param(None, "outside the dataset root and any registered external base", id="a-create-naming-no-base"),
        pytest.param("s3://{bucket}/models/victim/", "overlaps storage the catalog governs", id="a-create-naming-the-model-tree"),
        pytest.param(
            "s3://{corpus}/rented/pages/",
            "not inside an external blob base approved for warehouse 'lance_catalog'",
            id="a-create-naming-a-base-approved-for-another-warehouse",
        ),
    ],
)
def test_a_create_pointing_at_another_tenants_object_is_refused(estate: _Estate, requested: str | None, refusal: str) -> None:
    rows = pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([Blob.from_uri(estate.victim)])})

    created = estate.create("lance_catalog$db$thief", rows, requested.format(bucket=estate.bucket, corpus=estate.corpus) if requested else None)

    assert (created.status_code, created.json().get("code")) == (400, _INVALID_INPUT), created.text
    assert refusal in created.json()["detail"], created.text
    assert estate.client.post("/v1/table/lance_catalog$db$thief/describe", json={}).status_code == 404


def _carried(descriptor: object, base: str) -> Blob:
    """The `Blob` to write for an external blob a scan returned.

    A scanned `size` of 0 means the whole object. Written as a length it would read no bytes and raise nothing.
    """
    assert isinstance(descriptor, dict), descriptor
    assert descriptor["kind"] == EXTERNAL_KIND, descriptor
    absolute = f"{base.rstrip('/')}/{descriptor['blob_uri']}"
    if size := descriptor.get("size"):
        return Blob(uri=absolute, position=descriptor.get("position") or 0, size=size)
    return Blob.from_uri(absolute)


def test_a_derived_tier_takes_its_upstreams_carried_pointers(estate: _Estate) -> None:
    """A pipeline copies a table's external pointers into a new table created with the same base, and they read back."""
    base = f"s3://{estate.corpus}/media/pages/"
    estate.s3.put_object(Bucket=estate.corpus, Key="media/pages/p-1.bin", Body=b"PAGE-ONE")
    rows = pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([Blob.from_uri(f"{base}p-1.bin")])})
    raw = estate.create("lance_catalog$db$raw", rows.schema.empty_table(), base)
    assert raw.status_code == 200, raw.text
    raw_uri = str(raw.json()["location"])
    lance.write_dataset(rows, raw_uri, mode="append", storage_options=estate.key.in_clear())

    cleaned = estate.create("lance_catalog$db$cleaned", rows.schema.empty_table(), base)
    assert cleaned.status_code == 200, cleaned.text
    cleaned_uri = str(cleaned.json()["location"])

    [descriptor] = lance.dataset(raw_uri, storage_options=estate.key.in_clear()).to_table(columns=["payload"]).column("payload").to_pylist()
    carried = pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([_carried(descriptor, base)])})
    lance.dataset(cleaned_uri, storage_options=estate.key.in_clear()).merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(
        carried
    )
    assert [payload for _, payload in lance.dataset(cleaned_uri, storage_options=estate.key.in_clear()).read_blobs("payload", indices=[0])] == [b"PAGE-ONE"]


def _stored(estate: _Estate, location: str) -> dict[str, int]:
    """Every object under the table's `data/`, by key, with its size as the store lists it."""
    prefix = f"{location.removeprefix(f's3://{estate.bucket}/').rstrip('/')}/data/"
    pages = estate.s3.get_paginator("list_objects_v2").paginate(Bucket=estate.bucket, Prefix=prefix)
    return {str(item["Key"]): int(item["Size"]) for page in pages for item in page.get("Contents", [])}


def _size_answered(estate: _Estate, table: str) -> dict[str, Any]:
    answer = estate.client.get(f"/management/v1/table/lance_catalog$db${table}/size")
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


def _size_of(stored: dict[str, int], *, version: int) -> dict[str, Any]:
    """What the size door must answer for a version that holds exactly the objects `stored`."""
    blobs = sum(size for key, size in stored.items() if key.endswith(".blob"))
    return {"version": version, "bytes": sum(stored.values()), "blob_bytes": blobs, "complete": True}


def test_a_tables_size_is_what_its_latest_version_stores_and_not_what_it_points_at(estate: _Estate) -> None:
    """The answers are compared with a listing of the table's own `data/`, for each way Lance stores a value: in the data
    file, in a blob file several values share, in one of its own, and as a pointer to an object elsewhere."""
    base = f"s3://{estate.corpus}/media/pages/"
    estate.s3.put_object(Bucket=estate.corpus, Key="media/pages/film.bin", Body=b"f" * 90_000)
    films = {
        "plain": pa.array([b"p" * 90_000] * 2, pa.large_binary()),
        "inline": blob_array([b"i" * 40_000] * 2),
        "packed": blob_array([b"k" * 90_000] * 2),
        "dedicated": blob_array([b"d" * 5_000_000] * 2),
        "external": blob_array([Blob.from_uri(f"{base}film.bin")] * 2),
    }
    at: dict[str, str] = {}
    for table, film in films.items():
        created = estate.create(
            f"lance_catalog$db${table}", pa.table({"id": pa.array([1, 2], pa.int64()), "film": film}), base if table == "external" else None
        )
        assert created.status_code == 200, created.text
        at[table] = str(created.json()["location"])
    first = {table: _stored(estate, location) for table, location in at.items()}

    answered = {table: _size_answered(estate, table) for table in films}

    assert answered == {table: _size_of(first[table], version=1) for table in films}
    assert {table: size["blob_bytes"] for table, size in answered.items()} == {
        "plain": 0,
        "inline": 0,
        "packed": 180_000,
        "dedicated": 10_000_000,
        "external": 0,
    }
    assert answered["external"]["bytes"] < 90_000

    # A replaced version's files stay in the store, and a restore names them again under a commit of its own.
    small = pa.table({"id": pa.array([3], pa.int64()), "film": blob_array([b"s"])})
    path = "/v1/table/lance_catalog$db$packed"
    replaced = estate.client.post(f"{path}/insert?mode=overwrite", content=encode_arrow_stream(small), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert replaced.status_code == 200, replaced.text
    second = {key: size for key, size in _stored(estate, at["packed"]).items() if key not in first["packed"]}
    assert _size_answered(estate, "packed") == _size_of(second, version=2)
    restored = estate.client.post(f"{path}/restore", json={"version": 1})
    assert restored.status_code == 200, restored.text
    assert _size_answered(estate, "packed") == _size_of(first["packed"], version=3)

    # The catalog recorded nothing of a table written before it was registered. Its data files count at the size the table
    # gives them, so only blob files can be missing from the answer.
    written: dict[str, int] = {}
    for table, film in (("registered_plain", "plain"), ("registered", "packed")):
        outside = pa.table({"id": pa.array([1, 2], pa.int64()), "film": films[film]})
        where = f"s3://{estate.bucket}/{table}"
        lance.write_dataset(outside, where, storage_options=estate.key.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
        registered = estate.client.post(f"/v1/table/lance_catalog$db${table}/register", json={"location": table})
        assert registered.status_code == 200, registered.text
        written = _stored(estate, where)
        data_files = sum(size for key, size in written.items() if key.endswith(".lance"))
        assert _size_answered(estate, table) == {"version": 1, "bytes": data_files, "blob_bytes": 0, "complete": film == "plain"}

    # A restore brings such a file back under the schema of the version restored, which may no longer have the blob column.
    path = "/v1/table/lance_catalog$db$registered"
    dropped = estate.client.post(f"{path}/drop_columns", json={"columns": ["film"]})
    assert dropped.status_code == 200, dropped.text
    ids = encode_arrow_stream(pa.table({"id": pa.array([3], pa.int64())}))
    replaced = estate.client.post(f"{path}/insert?mode=overwrite", content=ids, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert replaced.status_code == 200, replaced.text
    for restored_version, version in ((2, 4), (1, 5)):
        restored = estate.client.post(f"{path}/restore", json={"version": restored_version})
        assert restored.status_code == 200, restored.text
        assert _size_answered(estate, "registered") == _size_of(written, version=version)


def test_a_base_over_the_model_tree_is_sanctioned_by_nothing_but_a_record(estate: _Estate) -> None:
    """A writer adds a base under `models/` to its table's manifest directly. The blob door serves nothing through it,
    and a dataset that declares it cannot be registered."""
    created = estate.create("lance_catalog$db$plant", pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([b"own"])}), None)
    assert created.status_code == 200, created.text
    location = str(created.json()["location"])
    planted = lance.DatasetBasePath(f"s3://{estate.bucket}/models/victim/", name="planted", is_dataset_root=False)
    lance.dataset(location, storage_options=estate.key.in_clear()).add_bases([planted])
    stolen = pa.table({"id": pa.array([2], pa.int64()), "payload": blob_array([Blob.from_uri(estate.victim)])})
    lance.write_dataset(stolen, location, mode="append", storage_options=estate.key.in_clear())
    lance.write_dataset(
        stolen,
        f"s3://{estate.bucket}/registered",
        initial_bases=[planted],
        storage_options=estate.key.in_clear(),
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )

    served = estate.client.get("/management/v1/table/lance_catalog$db$plant/blobs", params={"column": "payload", "row": 1})
    registered = estate.client.post("/v1/table/lance_catalog$db$registered/register", json={"location": "registered"})

    assert (served.status_code, registered.status_code) == (409, 400), (served.content[:200], registered.text)
    assert (served.json()["code"], registered.json()["code"]) == (_INVALID_TABLE_STATE, _INVALID_INPUT)


def test_a_registration_reaches_no_base_approved_for_another_warehouse(estate: _Estate) -> None:
    """A dataset is refused when it declares such a base, and also when it lies inside one, since its credentials would
    then cover what the base holds."""
    rented = lance.DatasetBasePath(f"s3://{estate.corpus}/rented/pages/", name="rented", is_dataset_root=False)
    rows = pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([b"own"])})
    lance.write_dataset(
        rows,
        f"s3://{estate.bucket}/pointing",
        initial_bases=[rented],
        storage_options=estate.key.in_clear(),
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )

    declaring = estate.client.post("/v1/table/lance_catalog$db$pointing/register", json={"location": "pointing"})
    inside = estate.client.post("/v1/table/lance_catalog$db$squatter/register", json={"location": "leased/squatter"})

    assert (declaring.status_code, declaring.json().get("code")) == (400, _INVALID_INPUT), declaring.text
    assert "not inside the table's own location" in declaring.json()["detail"], declaring.text
    assert (inside.status_code, inside.json().get("code")) == (400, _INVALID_INPUT), inside.text
    assert "overlaps a configured base" in inside.json()["detail"], inside.text
    for table in ("pointing", "squatter"):
        assert estate.client.post(f"/v1/table/lance_catalog$db${table}/describe", json={}).status_code == 404


def test_an_approved_base_naming_no_warehouse_is_refused_when_the_settings_are_read() -> None:
    """Such a base would be open to every warehouse, so the catalog does not start."""
    from pydantic import ValidationError

    from catalog.core.config import Settings

    with pytest.raises(ValidationError, match="name none"):
        Settings(s3_access_key_id="k", s3_secret_access_key="s", external_blob_bases={"s3://ext/media/": []})
