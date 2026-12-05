"""[[LH-209]] An external blob base is registered per table and only on request, and no vend grants one.

THE ESTATE is the real catalog app on a moto bucket whose ``models/`` prefix holds a victim model's
weights, with ``LANCE_EXTERNAL_BLOB_BASES`` naming that prefix and a separate
corpus bucket, and the lifespan's own vendor, whose token exchange is captured so the session
policy it would send is what the test reads. Measured before the fix: every create registered the
``models/`` base, so a plain create's read vend granted ``ListBucket`` and ``GetObject`` on
``<bucket>/models/*``, and a create whose rows named the victim's weights by ``Blob.from_uri`` was
accepted.

A base is requested the way ingest's catalog client requests it: the create door's ``external_blob_base``
parameter. The commit-side half (a fragment pointing at the victim through a base the writer planted) is
a case in ``test_a_forged_fragment_is_refused_and_the_table_is_unchanged.py``, beside every other forged
fragment.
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
        #: The estate key a writer's write vend stands in for.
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
    bucket, corpus = f"lh209-{uuid.uuid4().hex[:10]}", f"lh209c-{uuid.uuid4().hex[:10]}"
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
        # Each approved base names the warehouses it is approved for ([[LH-410]]): `rented/` is another warehouse's.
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
        # Its base is a pointer base the blob door serves: sanctioned, never granted, and never a reason to withhold the direct credential.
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
    granted = [(statement["Resource"], statement.get("Condition", {}).get("StringLike", {}).get("s3:prefix")) for statement in policy["Statement"]]
    assert granted == [(f"arn:aws:s3:::{estate.bucket}", [f"{prefix}/*"]), (f"arn:aws:s3:::{estate.bucket}/{prefix}/*", None)]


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
    """A scanned external descriptor in the shape a write takes, as a pipeline forwards it.

    A scan returns ``struct<kind, position, size, blob_id, blob_uri>`` and a write takes a ``Blob``. ``blob_uri`` is
    relative to the base, and a ``size`` of 0 means the whole object: passed back as a slice length it reads no bytes
    and raises nothing.
    """
    assert isinstance(descriptor, dict), descriptor
    assert descriptor["kind"] == EXTERNAL_KIND, descriptor
    absolute = f"{base.rstrip('/')}/{descriptor['blob_uri']}"
    if size := descriptor.get("size"):
        return Blob(uri=absolute, position=descriptor.get("position") or 0, size=size)
    return Blob.from_uri(absolute)


def test_a_derived_tier_takes_its_upstreams_carried_pointers(estate: _Estate) -> None:
    """A pipeline forwards an external upstream's pointers into the tier it creates through the catalog: it asks the
    create for the upstream's base, and a carried pointer then merges into the new tier and reads back."""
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


def test_a_base_over_the_model_tree_is_sanctioned_by_nothing_but_a_record(estate: _Estate) -> None:
    """A write-vend holder can write any manifest: a base inside the configured ``models/`` entry, planted with
    ``add_bases`` and pointed through, is refused at the blob door, and a dataset declaring one is refused at register."""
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
    """The register door admits a declared base inside an entry approved for its table's warehouse, and no table at a
    location inside any approved entry ([[LH-410]]): a dataset declaring a base under another warehouse's entry is
    refused, and so is one registered inside another warehouse's entry, whose vend would grant what that base holds."""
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
    """An approved base open to every warehouse is what the scoping exists to end ([[LH-410]]), so a deployment
    declaring one does not boot."""
    from pydantic import ValidationError

    from catalog.core.config import Settings

    with pytest.raises(ValidationError, match="name none"):
        Settings(s3_access_key_id="k", s3_secret_access_key="s", external_blob_bases={"s3://ext/media/": []})
