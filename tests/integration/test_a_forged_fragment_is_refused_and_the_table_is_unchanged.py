"""The catalog checks the fragments a client commits against their data files, and refuses a false one.

Lance would commit it, and the table would fail to open, lose blobs or answer rows nobody wrote. pylance reports a
refusal as an unknown outcome, so each case asks for its staged manifest again to read the catalog's answer.
"""

import copy
import hashlib
import json
import os
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import quote

import boto3
import httpx
import lance
import lance_namespace
import pyarrow as pa
import pytest
from lance import blob_array, blob_field
from lance.blob import Blob
from lance.dataset import Transaction
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from tests.live_server import serve


_INVALID_INPUT = 13
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64()), "a": ["a1", "a2"], "b": ["b1", "b2"]})
_STAGED = pa.table({"id": pa.array([3, 4], pa.int64()), "a": ["a3", "a4"], "b": ["b3", "b4"]})
#: Lance keeps a blob column's thresholds in the table's schema and refuses an append that names others.
_BLOB_SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False, metadata={"lance-schema:unenforced-primary-key": "true"}),
        pa.field("source_uri", pa.string()),
        blob_field("payload", nullable=False, inline_size_threshold=64 * 1024, dedicated_size_threshold=4 * 1024 * 1024),
    ]
)
#: Those thresholds put these inline, in one packed sidecar, and in a dedicated sidecar.
_PAYLOADS = (b"i" * 1024, b"p" * (100 * 1024), b"d" * (5 * 1024 * 1024))
#: The same payloads inside a struct and a list. All blob columns of a data file share its sidecars.
_NESTED_IMG = blob_field("img", inline_size_threshold=64 * 1024, dedicated_size_threshold=4 * 1024 * 1024)
_NESTED_BLOB_SCHEMA = pa.schema(
    [
        _BLOB_SCHEMA.field("id"),
        _BLOB_SCHEMA.field("source_uri"),
        pa.field("page", pa.struct([_NESTED_IMG])),
        pa.field("pages", pa.list_(blob_field("item", inline_size_threshold=64 * 1024, dedicated_size_threshold=4 * 1024 * 1024))),
    ]
)


def _blob_rows(units: list[tuple[str, bytes]], external_base: str | None = None, *, nested: bool = False) -> pa.Table:
    """Rows for `(source uri, bytes)` units: an external blob naming the uri when the table has a base, else the bytes.

    `nested` puts each payload in `page.img` and as the one element of `pages`.
    """
    ids = pa.array([int(hashlib.sha256(uri.encode()).hexdigest()[:15], 16) for uri, _ in units], pa.int64())
    sources = pa.array([uri for uri, _ in units], pa.string())
    values = [Blob.from_uri(uri) for uri, _ in units] if external_base else [payload for _, payload in units]
    if not nested:
        return pa.table({"id": ids, "source_uri": sources, "payload": blob_array(values)})
    pages = _NESTED_BLOB_SCHEMA.field("pages").type
    return pa.Table.from_arrays(
        [
            ids,
            sources,
            pa.StructArray.from_arrays([blob_array(values)], fields=[_NESTED_IMG]),
            pa.ListArray.from_arrays(pa.array(range(len(units) + 1), pa.int32()), blob_array(values), type=pages),
        ],
        schema=_NESTED_BLOB_SCHEMA,
    )


def _no_rows(*, nested: bool) -> pa.Table:
    """An empty table of `_blob_rows`' schema. pyarrow builds no empty array of an extension type inside a container."""
    return _blob_rows([], nested=True) if nested else _BLOB_SCHEMA.empty_table()


def _write(location: str, rows: pa.Table, key: dict[str, str]) -> list[dict[str, Any]]:
    """Write fragments under the table's `data/` as a vended writer does, and return their metadata as JSON."""
    return [json.loads(json.dumps(fragment.to_json())) for fragment in lance.fragment.write_fragments(rows, location, storage_options=key)]


class _Estate:
    """The catalog on a fresh bucket. The estate's key stands in for vended write credentials."""

    def __init__(self, url: str, client: httpx.Client, bucket: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.client = client
        self.stock = lance_namespace.connect("rest", {"uri": str(client.base_url)})
        self.bucket = bucket
        self.monkeypatch = monkeypatch
        #: The external blob base a create names, inside the approved bucket.
        self.external_base = f"s3://{bucket}-corpus/media/pages/"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def create(self, table: str, rows: pa.Table, external_blob_base: str | None = None) -> str:
        """Create the table through the door and return its location."""
        resp = self.client.post(
            f"/v1/table/{quote(table, safe='$')}/create",
            content=encode_arrow_stream(rows),
            params={"external_blob_base": external_blob_base} if external_blob_base else None,
            headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE},
        )
        assert resp.status_code == 200, resp.text
        return str(resp.json()["location"])

    def open(self, location: str) -> lance.LanceDataset:
        return lance.dataset(location, storage_options=self.key.in_clear())

    def put_uri(self, uri: str, body: bytes) -> None:
        bucket, _, key = uri.removeprefix("s3://").partition("/")
        self.s3.put_object(Bucket=bucket, Key=key, Body=body)

    def ids(self, location: str) -> list[int]:
        return sorted(self.open(location).to_table(columns=["id"]).column("id").to_pylist())

    def prefix(self, location: str) -> str:
        return location.removeprefix(f"s3://{self.bucket}/").rstrip("/")

    def keys(self, prefix: str) -> list[str]:
        listed = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=prefix)
        return [str(item["Key"]) for item in listed.get("Contents", [])]

    def version_residue(self, location: str) -> list[str]:
        """Objects under `_versions/` that are no version of the table, such as a staged manifest."""
        return [key for key in self.keys(f"{self.prefix(location)}/_versions/") if key.rsplit("/", 1)[-1][:1] in ("", "d")]


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Estate]:
    bucket = f"forged-{uuid.uuid4().hex[:10]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for name in (bucket, f"{bucket}-corpus"):
        s3.create_bucket(Bucket=name)
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_EXTERNAL_BLOB_BASES": json.dumps({f"s3://{bucket}/models/": ["lance_catalog"], f"s3://{bucket}-corpus/media/": ["lance_catalog"]}),
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with serve(app) as url, httpx.Client(base_url=url, timeout=120) as client:
        yield _Estate(moto_url, client, bucket, monkeypatch)
    get_settings.cache_clear()


class _Staged:
    """A table and one fragment a vended writer wrote under its `data/`, not yet committed."""

    def __init__(self, estate: _Estate, table: str, location: str, fragment: dict[str, Any]) -> None:
        self.estate = estate
        self.table = table
        self.location = location
        self.fragment = fragment
        #: The uuid the commit's transaction names. `None` lets pylance make one.
        self.transaction_uuid: str | None = None
        #: Whether the writer sets the variable without which pylance 15 refuses to commit data overlay files.
        self.writes_overlays = False

    def copy(self) -> dict[str, Any]:
        return copy.deepcopy(self.fragment)

    @property
    def file(self) -> dict[str, Any]:
        return self.fragment["files"][0]

    def put(self, path: str, body: bytes) -> None:
        self.estate.s3.put_object(Bucket=self.estate.bucket, Key=f"{self.estate.prefix(self.location)}/data/{path}", Body=body)

    def read(self, path: str) -> bytes:
        return self.estate.s3.get_object(Bucket=self.estate.bucket, Key=f"{self.estate.prefix(self.location)}/data/{path}")["Body"].read()


def _plain(estate: _Estate, **write: Any) -> _Staged:  # noqa: ANN401 — write_fragments' own keyword arguments
    table = f"lance_catalog$db$t{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ROWS)
    written = lance.fragment.write_fragments(_STAGED, location, storage_options=estate.key.in_clear(), **write)
    return _Staged(estate, table, location, json.loads(json.dumps(written[0].to_json())))


def _raw(estate: _Estate, *, external_base: str | None = None, nested: bool = False) -> _Staged:
    """A blob table, with an external base when one is named, and one fragment holding its own blobs."""
    table = f"lance_catalog$db$b{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _no_rows(nested=nested), external_base)
    units = [(f"file:///page-{i}.tif", payload) for i, payload in enumerate(_PAYLOADS)]
    written = _write(location, _blob_rows(units, nested=nested), estate.key.in_clear())
    return _Staged(estate, table, location, written[0])


def _raw_with_a_base(estate: _Estate, *, nested: bool = False) -> _Staged:
    return _raw(estate, external_base=estate.external_base, nested=nested)


def _raw_with_a_planted_base(estate: _Estate) -> _Staged:
    """A blob table to which a writer has added, without any door, another table's prefix as a second external base."""
    staged = _raw_with_a_base(estate)
    victim = f"s3://{estate.bucket}-corpus/media/victim/"
    estate.open(staged.location).add_bases([lance.DatasetBasePath(victim, name="planted", is_dataset_root=False)])
    estate.put_uri(f"{victim}scan.bin", b"VICTIM-SCAN")
    return staged


def _committed(estate: _Estate) -> _Staged:
    """A table whose first fragment lost row 1 to a delete, with that fragment's own file staged again."""
    table = f"lance_catalog$db$t{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ROWS)
    estate.open(location).delete("id = 1")
    held = estate.open(location).get_fragments()[0].metadata.to_json()
    fragment = {
        **json.loads(json.dumps(held)),
        "row_id_meta": None,
        "created_at_version_meta": None,
        "last_updated_at_version_meta": None,
        "deletion_file": None,
    }
    return _Staged(estate, table, location, fragment)


def _commit(staged: _Staged, fragments: list[dict[str, Any]], read_version: int) -> httpx.Response | None:
    """Commit `fragments` as an Append. Returns the catalog's answer when it refuses."""
    operation = lance.LanceOperation.Append([lance.FragmentMetadata.from_json(json.dumps(fragment)) for fragment in fragments])
    return _commit_operation(staged, operation, read_version)


def _commit_operation(staged: _Staged, operation: lance.LanceOperation.BaseOperation, read_version: int) -> httpx.Response | None:
    """Commit `operation` through the namespace. Returns the catalog's answer when it refuses."""
    table_id = staged.table.split("$")
    transaction = Transaction(read_version=read_version, operation=operation, uuid=staged.transaction_uuid or str(uuid.uuid4()))
    try:
        with pytest.MonkeyPatch.context() as env:
            if staged.writes_overlays:
                env.setenv("LANCE_ENABLE_UNSTABLE_DATA_OVERLAY_FILES", "1")
            lance.LanceDataset.commit(
                staged.location,
                transaction,
                storage_options=staged.estate.key.in_clear(),
                namespace_client=staged.estate.stock,
                table_id=table_id,
                namespace_client_managed_versioning=True,
            )
    except OSError:
        retained = [key for key in staged.estate.keys(f"{staged.estate.prefix(staged.location)}/_versions/") if ".manifest-" in key]
        assert len(retained) == 1, retained
        manifest_path = f"{staged.estate.bucket}/{retained[0]}".partition("/")[2]
        return staged.estate.client.post(
            f"/v1/table/{quote(staged.table, safe='$')}/version/create", json={"version": read_version + 1, "manifest_path": manifest_path}
        )
    return None


def _named_by(transaction_uuid: str) -> Callable[[_Staged], list[dict[str, Any]]]:
    """The writer's own fragment in a transaction named `transaction_uuid`.

    pylance commits any string there, and the catalog records the commit's author under it.
    """

    def forge(staged: _Staged) -> list[dict[str, Any]]:
        staged.transaction_uuid = transaction_uuid
        return [staged.copy()]

    return forge


def _external(uri: str, *, nested: bool = False) -> Callable[[_Staged], list[dict[str, Any]]]:
    """A fragment whose payload names `uri`, outside every base, as an external blob.

    `nested` names it only as the element of `pages`, with `page` null.
    """

    def forge(staged: _Staged) -> list[dict[str, Any]]:
        target = uri.format(bucket=staged.estate.bucket, base=staged.estate.external_base)
        if "secret" in target:
            staged.estate.put_uri(target, b"SECRET")
        batch = _blob_rows([(target, b"")], external_base=staged.estate.external_base, nested=nested)
        if nested:
            page = batch.column("page").combine_chunks()
            null_page = pa.StructArray.from_arrays(page.flatten(), fields=list(page.type), mask=pa.array([True]))
            batch = batch.set_column(batch.schema.get_field_index("page"), _NESTED_BLOB_SCHEMA.field("page"), null_page)
        written = lance.fragment.write_fragments(batch, staged.location, storage_options=staged.estate.key.in_clear(), allow_external_blob_outside_bases=True)
        return [json.loads(json.dumps(written[0].to_json()))]

    return forge


def _with(**changes: Any) -> Callable[[_Staged], list[dict[str, Any]]]:  # noqa: ANN401 — any FragmentMetadata field
    def forge(staged: _Staged) -> list[dict[str, Any]]:
        fragment = staged.copy()
        fragment.update(changes)
        return [fragment]

    return forge


def _with_file(**changes: Any) -> Callable[[_Staged], list[dict[str, Any]]]:  # noqa: ANN401 — any DataFile field
    def forge(staged: _Staged) -> list[dict[str, Any]]:
        fragment = staged.copy()
        fragment["files"][0].update(changes)
        return [fragment]

    return forge


def _rows(delta: int) -> Callable[[_Staged], list[dict[str, Any]]]:
    return lambda staged: _with(physical_rows=staged.fragment["physical_rows"] + delta)(staged)


def _bigger_than_written(staged: _Staged) -> list[dict[str, Any]]:
    return _with_file(file_size_bytes=staged.file["file_size_bytes"] + 100)(staged)


def _garbage_file(staged: _Staged) -> list[dict[str, Any]]:
    staged.put("0garbage.lance", os.urandom(64))
    return _with_file(path="0garbage.lance", file_size_bytes=64)(staged)


def _copied_row_ids(staged: _Staged) -> list[dict[str, Any]]:
    committed = staged.estate.open(staged.location).get_fragments()[0].metadata.to_json()
    return _with(row_id_meta=committed["row_id_meta"])(staged)


def _an_overlay(staged: _Staged) -> list[dict[str, Any]]:
    staged.writes_overlays = True
    return _with(overlays=[{"data_file": copy.deepcopy(staged.file), "offsets": [0]}])(staged)


def _outside_data(staged: _Staged) -> list[dict[str, Any]]:
    """The writer's own file, one directory down. The store has it, but Lance escapes the `/` and cannot read it."""
    staged.put(f"sub/{staged.file['path']}", staged.read(staged.file["path"]))
    return _with_file(path=f"sub/{staged.file['path']}")(staged)


def _declared_2_2(staged: _Staged) -> list[dict[str, Any]]:
    return _with_file(file_major_version=2, file_minor_version=2)(staged)


def _missing_sidecar(sidecar_id: int) -> Callable[[_Staged], list[dict[str, Any]]]:
    """The staged fragment with one sidecar deleted. A sidecar's file name is its id in 32 binary digits, lowest first."""

    def forge(staged: _Staged) -> list[dict[str, Any]]:
        stem = staged.file["path"].removesuffix(".lance")
        sidecar = f"{staged.estate.prefix(staged.location)}/data/{stem}/{format(sidecar_id, '032b')[::-1]}.blob"
        assert sidecar in staged.estate.keys(f"{staged.estate.prefix(staged.location)}/data/{stem}/"), f"precondition: {sidecar} was written"
        staged.estate.s3.delete_object(Bucket=staged.estate.bucket, Key=sidecar)
        return [staged.copy()]

    return forge


@pytest.mark.parametrize(
    ("stage", "forge", "refusal"),
    [
        pytest.param(_plain, _bigger_than_written, "declare a file_size_bytes the object does not have", id="file-size-plus-100"),
        pytest.param(_plain, _garbage_file, "is not a readable Lance file", id="64-byte-garbage-file"),
        pytest.param(_plain, _with_file(path="0absent.lance"), "data file(s) not present under the table location", id="data-file-absent"),
        pytest.param(_plain, _rows(+1), "rows and the fragment declares physical_rows=3", id="physical-rows-over"),
        pytest.param(_plain, _rows(-1), "rows and the fragment declares physical_rows=1", id="physical-rows-under"),
        pytest.param(_plain, _with_file(column_indices=[5, 6, 7]), "its footer has 3 columns", id="column-indices-past-the-file"),
        pytest.param(_plain, _copied_row_ids, "reuse stable row ids below the table's next row id", id="copied-row-id-meta"),
        pytest.param(_plain, _an_overlay, "the staged manifest cannot be opened", id="overlay"),
        pytest.param(_plain, _with(files=[]), "name no data file", id="no-data-file"),
        pytest.param(_plain, _with_file(fields=[0, 2, 1]), "its columns are the table's field ids [0, 1, 2]", id="fields-permuted"),
        pytest.param(_plain, _with_file(fields=[0, 1, -2]), "fields must be a non-empty list of field ids", id="fields-tombstone"),
        pytest.param(_plain, _outside_data, "is not a bare file name", id="path-outside-data"),
        pytest.param(lambda estate: _plain(estate, data_storage_version="2.1"), _declared_2_2, "its footer is file format 2.1", id="footer-2.1-declared-2.2"),
        pytest.param(lambda estate: _plain(estate, data_storage_version="2.3"), _declared_2_2, "its footer is file format 2.3", id="footer-2.3-declared-2.2"),
        pytest.param(_raw, _missing_sidecar(1), "points into a blob sidecar that is missing", id="missing-blob-sidecar"),
        pytest.param(
            _raw_with_a_base, _external("s3://{bucket}/elsewhere/secret.bin"), "an external blob is a path relative to", id="external-blob-absolute-uri"
        ),
        pytest.param(
            lambda estate: _raw_with_a_base(estate, nested=True),
            _external("s3://{bucket}/elsewhere/secret.bin", nested=True),
            "of blob column 'pages[0]' points at 's3://",
            id="nested-external-blob-absolute-uri",
        ),
        pytest.param(_raw_with_a_base, _external("{base}absent.bin"), "which does not exist", id="external-blob-missing-target"),
        pytest.param(
            _raw,
            _external("s3://{bucket}/elsewhere/secret.bin"),
            "/elsewhere/secret.bin' as an external blob, and the table has no external blob base",
            id="external-blob-without-a-base",
        ),
        pytest.param(_plain, lambda staged: [staged.copy(), staged.copy()], "one data file is named twice", id="same-file-in-two-fragments"),
        pytest.param(_committed, lambda staged: [staged.copy()], "names data file(s) the table already holds", id="re-append-a-held-file-after-a-delete"),
        pytest.param(_plain, _named_by(" ".join(["not", "a", "uuid"])), "names no transaction with a canonical uuid", id="transaction-uuid-not-a-uuid"),
        pytest.param(_plain, _named_by(str(uuid.UUID(int=0xABCDEF)).upper()), "names no transaction with a canonical uuid", id="transaction-uuid-upper-case"),
    ],
)
def test_a_forged_fragment_is_refused_and_the_table_is_unchanged(
    estate: _Estate, stage: Callable[[_Estate], _Staged], forge: Callable[[_Staged], list[dict[str, Any]]], refusal: str
) -> None:
    staged = stage(estate)
    before, rows = estate.open(staged.location).version, estate.ids(staged.location)
    fragments = forge(staged)

    resp = _commit(staged, fragments, before)

    assert resp is not None, "the forged commit was finalized"
    assert (resp.status_code, resp.json().get("code")) == (400, _INVALID_INPUT), resp.text
    assert refusal in resp.json()["detail"], resp.text
    assert "_versions/" not in resp.text, "the refusal quotes a path of the catalog's own copy"
    assert ".rs:" not in resp.text, "the refusal quotes Lance's source"
    assert estate.open(staged.location).version == before, "the refused commit still minted a version"
    assert estate.ids(staged.location) == rows
    assert estate.version_residue(staged.location) == []


def test_a_commit_through_a_base_planted_inside_an_approved_entry_is_refused_on_the_base(estate: _Estate) -> None:
    """An approved bucket holds many tables' sources. A base inside it that no door recorded for this table would let the
    writer read another table's objects."""
    staged = _raw_with_a_planted_base(estate)
    before, rows = estate.open(staged.location).version, estate.ids(staged.location)
    fragments = _external("s3://{bucket}-corpus/media/victim/scan.bin")(staged)

    resp = _commit(staged, fragments, before)

    assert resp is not None, "the forged commit was finalized"
    assert (resp.status_code, resp.json().get("code")) == (409, 19), resp.text
    assert "not in the catalog's record for it" in resp.json()["detail"], resp.text
    assert estate.open(staged.location).version == before, "the refused commit still minted a version"
    assert estate.ids(staged.location) == rows


def test_a_blob_written_into_a_fragment_the_table_holds_is_judged_as_a_new_fragments_blob_is(estate: _Estate) -> None:
    """A `DataReplacement` adds a data file to a fragment the table already holds. Lance commits one naming another
    bucket's object as an external blob, and the catalog would then read that object with its own key."""
    staged = _raw_with_a_base(estate)
    assert _commit(staged, [staged.copy()], estate.open(staged.location).version) is None
    held = estate.open(staged.location).get_fragments()[0]
    before, rows = estate.open(staged.location).version, estate.ids(staged.location)
    secret = f"s3://{estate.bucket}/elsewhere/secret.bin"
    estate.put_uri(secret, b"SECRET")
    kept = held.to_table(columns=["id", "source_uri"])
    pointers = kept.append_column(_BLOB_SCHEMA.field("payload"), blob_array([Blob.from_uri(secret)] * kept.num_rows))
    (written,) = lance.fragment.write_fragments(pointers, staged.location, storage_options=estate.key.in_clear(), allow_external_blob_outside_bases=True)
    replacement = lance.LanceOperation.DataReplacement([lance.LanceOperation.DataReplacementGroup(held.fragment_id, written.files[0])])

    resp = _commit_operation(staged, replacement, before)

    assert resp is not None, "the replacement was finalized"
    assert (resp.status_code, resp.json().get("code")) == (400, _INVALID_INPUT), resp.text
    assert "an external blob is a path relative to" in resp.json()["detail"], resp.text
    assert (estate.open(staged.location).version, estate.ids(staged.location)) == (before, rows)


def test_a_writers_own_blob_fragments_commit_through_every_check(estate: _Estate) -> None:
    """Blobs of every placement, and an external blob under the table's approved base, in fields inside a struct and a
    list."""
    table = f"lance_catalog$db$b{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _no_rows(nested=True), estate.external_base)
    source = f"{estate.external_base}page-external.tif"
    estate.put_uri(source, b"external-page")
    units = [(f"file:///page-{i}.tif", payload) for i, payload in enumerate(_PAYLOADS)]
    managed = _write(location, _blob_rows(units, nested=True), estate.key.in_clear())
    external = _write(location, _blob_rows([(source, b"external-page")], external_base=estate.external_base, nested=True), estate.key.in_clear())
    before = estate.open(location).version

    refused = _commit(_Staged(estate, table, location, managed[0]), [*managed, *external], before)

    assert refused is None, refused.text
    landed = estate.open(location)
    assert landed.version == before + 1
    assert landed.count_rows() == len(_PAYLOADS) + 1
    payloads = landed.scanner(blob_handling="all_binary").to_table().to_pylist()
    expected = [*_PAYLOADS, b"external-page"]
    assert [row["page"]["img"] for row in payloads] == expected
    assert [row["pages"] for row in payloads] == [[payload] for payload in expected]
    assert estate.version_residue(location) == []


def test_a_writers_own_fragment_of_a_packed_struct_commits(estate: _Estate) -> None:
    """A packed struct is one column of the data file, at the top level and inside a struct that is not packed."""
    inner = pa.struct([pa.field("a", pa.int64()), pa.field("b", pa.string())])
    packed = {"lance-encoding:packed": "true"}
    schema = pa.schema(
        [
            pa.field("id", pa.int64()),
            pa.field("p", pa.struct([pa.field("x", pa.float32()), pa.field("label", pa.string())]), metadata=packed),
            pa.field("q", pa.struct([pa.field("y", pa.float32()), pa.field("inner", inner, metadata=packed)])),
        ]
    )
    table = f"lance_catalog$db$p{uuid.uuid4().hex[:8]}"
    location = estate.create(table, schema.empty_table())
    rows = pa.Table.from_pylist(
        [{"id": i, "p": {"x": float(i), "label": f"l{i}"}, "q": {"y": float(i), "inner": {"a": i, "b": f"b{i}"}}} for i in (1, 2)], schema=schema
    )
    staged = _write(location, rows, estate.key.in_clear())
    before = estate.open(location).version

    refused = _commit(_Staged(estate, table, location, staged[0]), staged, before)

    assert refused is None, refused.text
    assert estate.ids(location) == [1, 2]


def test_a_writers_own_fragment_of_a_struct_a_2_0_file_packs_commits(estate: _Estate) -> None:
    """File version 2.0 packs a struct whatever its `packed` value says, `false` included, so the struct is one column."""
    point = pa.struct([pa.field("x", pa.float32()), pa.field("y", pa.int32())])
    schema = pa.schema([pa.field("id", pa.int64()), pa.field("p", point, metadata={"lance-encoding:packed": "false"})])
    rows = pa.Table.from_pylist([{"id": i, "p": {"x": float(i), "y": i}} for i in (1, 2)], schema=schema)
    location = f"s3://{estate.bucket}/legacy20"
    lance.write_dataset(rows.slice(0, 1), location, data_storage_version="2.0", enable_stable_row_ids=True, storage_options=estate.key.in_clear())
    table = "lance_catalog$db$legacy20"
    registered = estate.client.post(f"/v1/table/{quote(table, safe='$')}/register", json={"location": "legacy20"})
    assert registered.status_code == 200, registered.text
    staged = [
        json.loads(json.dumps(fragment.to_json()))
        for fragment in lance.fragment.write_fragments(rows.slice(1, 1), location, storage_options=estate.key.in_clear(), data_storage_version="2.0")
    ]
    before = estate.open(location).version

    refused = _commit(_Staged(estate, table, location, staged[0]), staged, before)

    assert refused is None, refused.text
    assert estate.ids(location) == [1, 2]
