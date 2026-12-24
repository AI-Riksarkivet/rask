"""The served catalog a stock Lance client commits to, and the manifests a client can stage there by hand."""

import struct
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import boto3
import httpx
import lance
import lance_namespace
import pytest
from pydantic import BaseModel

from catalog.core import manifest_bytes
from lakehouse.governed import fga_reads, fga_writes
from lakehouse.lancekit import manifest_wire
from lakehouse.storage.client import S3Client
from tests.callers import person
from tests.live_server import serve


TOKEN = {"Authorization": "Bearer t"}
TABLE = ["lance_catalog", "db", "t"]


class Served(BaseModel):
    url: str
    #: The local root the tables live under, for reading a staged manifest back. `None` on an object store.
    root: Path | None
    #: What a client passes to reach the store itself: nothing on a local root.
    storage_options: dict[str, str] = {}
    #: The test's own OpenFGA store when the catalog decides on it. With none, every authorization decision allows.
    fga: Any = None

    def stock(self, context: dict[str, str] | None = None) -> lance_namespace.LanceNamespace:
        """pylance's REST namespace, sending `context` as request headers on every call (`headers.<name>`)."""
        headers = {f"headers.{name}": value for name, value in (context or {}).items()}
        return lance_namespace.connect("rest", {"uri": self.url, "headers.Authorization": TOKEN["Authorization"], **headers})


def local_root(tmp_path: Path) -> dict[str, str]:
    """The settings of a catalog whose tables lie under `tmp_path`."""
    return {
        "LANCE_REST_ROOT": str(tmp_path / "root"),
        "LANCE_CONTROL_ROOT": str(tmp_path / "control"),
        "LANCE_S3_ACCESS_KEY_ID": "unused",
        "LANCE_S3_SECRET_ACCESS_KEY": "unused",
        # The reconciler runs, so `version/create` files each commit; its timer claims one window at the start and no other.
        "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": "86400",
    }


def serve_catalog(served: Served, env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[Served]:
    """Run the catalog under uvicorn with the settings `env`, alice signed in, and yield `served` with its URL."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        **env,
    }.items():
        monkeypatch.setenv(key, value)

    async def check(_client: object, **_kw: object) -> bool:
        return True

    if served.fga is None:
        monkeypatch.setattr(fga_reads, "check", check)
        monkeypatch.setattr(fga_writes, "grant_on_create", AsyncMock())
        monkeypatch.setattr(fga_writes, "grant_before_arrival", AsyncMock())
        monkeypatch.setattr(fga_writes, "name_child", AsyncMock())
        monkeypatch.setattr(fga_writes, "revoke_object_tuples", AsyncMock(return_value=[]))
    from catalog.api.dependencies import request_settings
    from catalog.core.config import Settings, get_settings

    get_settings.cache_clear()
    from catalog.main import app

    # Auth is turned on after startup, or the lifespan would dial the issuer. A governed catalog has a loopback issuer to
    # dial and builds its OpenFGA client itself.
    signed_in = (
        get_settings()
        if served.fga is not None
        else get_settings().model_copy(
            update={
                "oidc_enabled": True,
                "oidc_issuer": "https://idp.example",
                "oidc_audience": "lance",
                "fga_enabled": True,
                "fga_api_url": "http://openfga:8080",
            }
        )
    )
    assert isinstance(signed_in, Settings)

    with serve(app) as url:
        verifier = MagicMock()
        verifier.verify.return_value = person("alice")
        app.state.oidc = verifier
        if served.fga is None:
            fga_client = MagicMock()
            fga_client.close = AsyncMock()
            app.state.fga = fga_client
        app.dependency_overrides[request_settings] = lambda: signed_in
        served.url = url
        yield served
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def opened(stock: lance_namespace.LanceNamespace, storage_options: dict[str, str] | None = None) -> lance.LanceDataset:
    return lance.dataset(namespace_client=stock, table_id=TABLE, storage_options=storage_options or None)


def varint_field(number: int, value: int | bytes | None) -> bytes:
    """Varint field `number` holding `value`, as the wire carries it."""
    assert isinstance(value, int), f"field {number} holds no varint"
    return manifest_wire.encode_varint(number << 3) + manifest_wire.encode_varint(value)


def with_message_fields(manifest: bytes, edit: Callable[[int, int | bytes | None], bytes | None]) -> bytes:
    """`manifest` with each top-level field of its `Manifest` message written as `edit(number, value)` answers, or left as it
    was where that is `None`."""
    message, at, written = manifest_bytes.manifest_message(manifest), 0, bytearray()
    while at < len(message):
        start = at
        number, value, at = manifest_wire.next_field(message, at)
        edited = edit(number, value)
        written += message[start:at] if edited is None else edited
    offset, major, minor, magic = struct.unpack("<QHH4s", manifest[-16:])
    return manifest[:offset] + struct.pack("<I", len(written)) + written.take_bytes() + struct.pack("<QHH4s", offset, major, minor, magic)


def detached(root: Path, operation: lance.LanceOperation.BaseOperation, read_version: int) -> bytes:
    """The manifest a detached commit of `operation` writes."""
    commit = lance.LanceDataset.commit(str(root), operation, read_version=read_version, detached=True)
    return (root / f"_versions/d{commit.version}.manifest").read_bytes()


def carrying(manifest: bytes, transaction: bytes) -> bytes:
    """`manifest` with `transaction` as its inline transaction, which an Append's manifest keeps at offset 0."""
    message = manifest_bytes.manifest_message(manifest)
    assert manifest_bytes.varint_field(message, manifest_bytes.TRANSACTION_SECTION_FIELD) == 0
    section = struct.pack("<I", len(transaction)) + transaction
    major, minor = struct.unpack_from("<HH", manifest, len(manifest) - 8)
    return section + struct.pack("<I", len(message)) + message + struct.pack("<QHH4s", len(section), major, minor, b"LANC")


def staged_with(
    operation: Callable[[lance.LanceDataset], lance.LanceOperation.BaseOperation], number: int, value: int
) -> Callable[[lance_namespace.LanceNamespace], None]:
    """`operation`'s own manifest, staged as the table's next version with its varint field `number` set to `value`:
    `next_row_id` (14) or `max_fragment_id` (11). Only the manifest a writer stages carries these counters."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        dataset = opened(stock)
        root = Path(dataset.uri.removeprefix("file://"))
        manifest = detached(root, operation(dataset), dataset.version)
        edited = with_message_fields(manifest, lambda field, _: varint_field(number, value) if field == number else None)
        staged = root / f"_versions/{(1 << 64) - 1 - (dataset.version + 1)}.manifest-{uuid.uuid4()}"
        staged.write_bytes(manifest_bytes.with_manifest_version(edited, dataset.version + 1))

    return stage


def answer_to_the_staged_commit(served: Served, table: str, version: int, *, branch: str | None = None, location: str | None = None) -> tuple[int, int, str]:
    """The status, spec code and detail the catalog answers for the one manifest staged for `table` (or `branch`) at `version`.

    pylance hides the answer behind an unknown outcome but keeps its staged manifest, so asking again shows it.
    """
    ref = f"tree/{branch}/" if branch is not None else ""
    if location is None:
        location = httpx.post(f"{served.url}/v1/table/{table}/describe", json={"vend_credentials": False}, headers=TOKEN).json()["location"]
    pending = staged_manifests(served, location, ref)
    assert len(pending) == 1, f"one staged manifest of {table} awaits its answer, found {pending}: none means the commit landed"
    (staged,) = pending
    request = {"version": version, "manifest_path": staged, **({"branch": branch} if branch is not None else {})}
    again = httpx.post(f"{served.url}/v1/table/{table}/version/create", json=request, headers=TOKEN)
    body = again.json()
    return again.status_code, body.get("code"), body.get("detail", "")


def staged_manifests(served: Served, location: str, ref: str) -> list[str]:
    """The object-store path of each manifest staged under the ref's `_versions/`, as pylance names it."""
    if served.root is not None:
        return [path.relative_to("/").as_posix() for path in Path(location.removeprefix("file://")).glob(f"{ref}_versions/*.manifest-*")]
    bucket, _, key = location.removeprefix("s3://").partition("/")
    listed = s3_of(served).list_objects_v2(Bucket=bucket, Prefix=f"{key}/{ref}_versions/")
    return [item["Key"] for item in listed.get("Contents", []) if ".manifest-" in item["Key"]]


def s3_of(served: Served) -> S3Client:
    """A client of the store at the endpoint and key the stock client reaches it with."""
    options = served.storage_options
    return boto3.client(
        "s3",
        endpoint_url=options["aws_endpoint"],
        region_name=options["aws_region"],
        aws_access_key_id=options["aws_access_key_id"],
        aws_secret_access_key=options["aws_secret_access_key"],
    )
