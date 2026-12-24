"""The store credential a caller is given reaches only the files its rights let it change.

A writer may put data files and a staged manifest `_versions/<n>.manifest-<uuid>`, and never a final manifest, a branch
or a tag: the catalog makes the commit. Maintenance may delete files but no branch or tag, since each keeps versions from
cleanup. moto does not enforce session policies, so its IAM evaluator judges the policy it recorded.
"""

import json
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import boto3
import httpx
import lance
import lance_namespace
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import ErrorCode
from moto.sts.models import sts_backends

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import control_prefixes
from tests import seeding
from tests.iam_verdict import permits
from tests.live_server import serve
from tests.postgres_server import PostgresDatabase


_SCHEMA = pa.schema([("id", pa.int64()), lance.blob_field("payload")])
_TABLE = "lance_catalog$db$pages"


def _rows(ids: list[int], blob_bytes: int = 16) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "payload": lance.blob_array([bytes(blob_bytes) for _ in ids])}, schema=_SCHEMA)


class _Estate:
    """The catalog on moto with one table and a branch of it."""

    def __init__(self, client: httpx.Client, s3: Any, bucket: str, database_url: str) -> None:  # noqa: ANN401 — a boto3 S3 client
        self.client, self.s3, self.bucket, self.database_url = client, s3, bucket, database_url
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        self.location = self.create(_TABLE)
        created = client.post(f"/v1/table/{_TABLE}/branches/create", json={"name": "b1"})
        assert created.status_code == 200, created.text

    def create(self, table: str) -> str:
        created = self.client.post(f"/v1/table/{table}/create", content=encode_arrow_stream(_rows([0])), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert created.status_code == 200, created.text
        return str(created.json()["location"])

    def vend(self, tier: str, branch: str = "") -> tuple[dict[str, str], dict[str, Any]]:
        """The storage options the door gives, and the session policy moto recorded for them."""
        params = {"tier": tier, **({"branch": branch} if branch else {})}
        vended = self.client.post(f"/management/v1/table/{_TABLE}/credentials", params=params)
        assert vended.status_code == 200, vended.text
        assert vended.json()["mode"] == "direct", vended.text
        options = vended.json()["credentials"]["storage_options"]
        session = next(role for role in sts_backends["123456789012"]["aws"].assumed_roles if role.access_key_id == options["aws_access_key_id"])
        return options, json.loads(session.policy)

    def keys(self) -> set[str]:
        return {o["Key"] for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket) for o in page.get("Contents", [])}


@pytest.fixture
def estate(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> Iterator[_Estate]:
    bucket = f"vended-{uuid.uuid4().hex[:10]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.create_bucket(Bucket=bucket)
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "LANCE_S3_STS_ENDPOINT": moto_url,
        "LANCE_S3_ASSUME_ROLE_ARN": "arn:aws:iam::123456789012:role/lance-vend",
        "LANCE_VENDING_MODE": "web_identity",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with serve(app) as url, httpx.Client(base_url=url, timeout=120) as client:
        yield _Estate(client, s3, bucket, catalog_database.url)
    get_settings.cache_clear()


def _within(location: str, bucket: str) -> str:
    return location.removeprefix(f"s3://{bucket}/").rstrip("/")


_Tier = Literal["read", "write", "maintain"]


@pytest.mark.parametrize(
    ("tier", "branch", "action", "relative", "allowed"),
    [
        pytest.param("read", "", "s3:GetObject", "_versions/1.manifest", True, id="read-reads"),
        pytest.param("read", "", "s3:PutObject", "data/f.lance", False, id="read-cannot-write"),
        pytest.param("write", "", "s3:GetObject", "_versions/1.manifest", True, id="write-reads-the-table"),
        pytest.param("write", "", "s3:PutObject", "data/f.lance", True, id="write-data-file"),
        pytest.param("write", "", "s3:PutObject", "data/f/1.blob", True, id="write-blob-sidecar"),
        pytest.param("write", "", "s3:AbortMultipartUpload", "data/f.lance", True, id="write-aborts-its-upload"),
        pytest.param("write", "", "s3:DeleteObject", "data/f.lance", False, id="write-cannot-delete-data"),
        pytest.param("write", "", "s3:PutObject", "_versions/9.manifest", False, id="write-cannot-commit"),
        pytest.param("write", "", "s3:DeleteObject", "_versions/1.manifest", False, id="write-cannot-delete-a-version"),
        pytest.param("write", "", "s3:PutObject", "_versions/9.manifest-0b1c", True, id="write-stages-a-manifest"),
        pytest.param("write", "", "s3:PutObject", "_versions/18446744073709551606.manifest", False, id="write-cannot-commit-v2-naming"),
        pytest.param("write", "", "s3:PutObject", "_versions/9.manifest-0b1c.manifest", False, id="write-cannot-plant-a-final-name"),
        pytest.param("write", "", "s3:PutObject", "_versions/latest_version_hint.json", False, id="write-cannot-move-the-hint"),
        pytest.param("write", "", "s3:PutObject", "_transactions/9-x.txn", True, id="write-stages-a-transaction"),
        pytest.param("write", "", "s3:PutObject", "_deletions/0-1-1.arrow", True, id="write-stages-a-deletion"),
        pytest.param("write", "", "s3:PutObject", "_indices/u/index.idx", True, id="write-stages-an-index"),
        pytest.param("write", "", "s3:PutObject", "_refs/tags/t.json", False, id="write-cannot-move-a-tag"),
        pytest.param("write", "", "s3:PutObject", "_refs/branches/b2.json", False, id="write-cannot-forge-a-branch"),
        pytest.param("write", "", "s3:PutObject", "tree/b1/data/f.lance", True, id="write-stages-on-a-branch"),
        pytest.param("write", "", "s3:PutObject", "tree/b1/_versions/9.manifest", False, id="write-cannot-commit-on-a-branch"),
        pytest.param("write", "", "s3:PutObject", "_mem_wal/0/x", False, id="write-cannot-write-the-mem-wal"),
        pytest.param("write", "b1", "s3:PutObject", "tree/b1/data/f.lance", True, id="branch-write-data-file"),
        pytest.param("write", "b1", "s3:PutObject", "tree/b1/_versions/9.manifest-0b1c", True, id="branch-write-stages-a-manifest"),
        pytest.param("write", "b1", "s3:PutObject", "tree/b1/_versions/9.manifest", False, id="branch-write-cannot-commit"),
        pytest.param("write", "b1", "s3:PutObject", "tree/b1/_transactions/9-x.txn", True, id="branch-write-stages-a-transaction"),
        pytest.param("write", "b1", "s3:PutObject", "_versions/9.manifest-0b1c", False, id="branch-write-cannot-stage-on-main"),
        pytest.param("write", "b1", "s3:PutObject", "data/f.lance", False, id="branch-write-cannot-write-main"),
        pytest.param("maintain", "", "s3:PutObject", "_versions/9.manifest", False, id="maintain-cannot-commit"),
        pytest.param("maintain", "", "s3:PutObject", "data/f.lance", False, id="maintain-cannot-write-a-file"),
        pytest.param("maintain", "", "s3:DeleteObject", "_versions/1.manifest", True, id="maintain-cleans-up-versions"),
        pytest.param("maintain", "", "s3:DeleteObject", "tree/b1/data/f.lance", True, id="maintain-cleans-up-branches"),
        pytest.param("maintain", "b1", "s3:PutObject", "tree/b1/_versions/9.manifest", False, id="branch-maintain-cannot-commit"),
        pytest.param("maintain", "", "s3:PutObject", "_refs/branches/b2.json", False, id="maintain-cannot-pin-a-version"),
        pytest.param("maintain", "", "s3:DeleteObject", "_refs/tags/t.json", False, id="maintain-cannot-unpin-a-version"),
    ],
)
def test_a_vend_permits_only_what_its_tier_may_change(estate: _Estate, tier: _Tier, branch: str, action: str, relative: str, allowed: bool) -> None:
    _, policy = estate.vend(tier, branch)

    assert permits(policy, action, estate.bucket, f"{_within(estate.location, estate.bucket)}/{relative}") is allowed
    # An IAM `*` also matches `/`. A resource without the slash after the table's directory would reach `<table>_secret/`.
    sibling = f"{_within(estate.location, estate.bucket)}_secret/{relative}"
    assert not permits(policy, action, estate.bucket, sibling), "a prefix sibling of the table is never reached"


@pytest.mark.parametrize(
    ("tier", "answer"),
    [
        pytest.param("maintain", (409, "application/problem+json", ErrorCode.INVALID_TABLE_STATE), id="maintain-refused"),
        pytest.param("write", (200, "application/json", None), id="write-still-vended"),
    ],
)
def test_a_held_table_is_vended_no_maintain_tier(estate: _Estate, tier: _Tier, answer: tuple[int, str, int | None]) -> None:
    """The policy of the table keeps its whole history, and a maintain credential could delete any version of it.

    Readers and writers get theirs as before.
    """
    held = estate.client.post(f"/management/v1/table/{_TABLE}/policy/set", json={"cleanup_enabled": False})
    assert held.status_code == 200, held.text

    vended = estate.client.post(f"/management/v1/table/{_TABLE}/credentials", params={"tier": tier})

    assert (vended.status_code, vended.headers["content-type"], vended.json().get("code")) == answer, vended.text


def _dropped(estate: _Estate, monkeypatch: pytest.MonkeyPatch, *, grace_days: str, name: str = "gone") -> tuple[str, str]:
    """Drop a table into the trash for `grace_days`. Returns its uuid and location."""
    from catalog.core.config import get_settings

    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", grace_days)
    get_settings.cache_clear()
    location = estate.create(f"lance_catalog$db${name}")
    described = estate.client.post(f"/v1/table/lance_catalog$db${name}/describe", json={})
    assert described.status_code == 200, described.text
    dropped = estate.client.post(f"/v1/table/lance_catalog$db${name}/drop")
    assert dropped.status_code == 200, dropped.text
    return str(described.json()["properties"][UUID_PROPERTY]), location


def _row(estate: _Estate, uuid: str) -> dict[str, Any]:
    row = seeding.read_trash(estate.database_url, uuid)
    assert row is not None, f"the trash holds no row for {uuid}"
    return row


def _due(estate: _Estate, monkeypatch: pytest.MonkeyPatch, *, name: str = "gone") -> tuple[str, str]:
    """A table in the trash past its deadline: its uuid and location."""
    uuid, location = _dropped(estate, monkeypatch, grace_days="7", name=name)
    seeding.age_trash(estate.database_url, uuid, by=timedelta(days=8))
    return uuid, location


def _released(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A table in the trash that the catalog's door has released: its uuid and location."""
    uuid, location = _due(estate, monkeypatch)
    released = estate.client.post(f"/management/v1/trash/table/{uuid}/release")
    assert released.status_code == 200, released.text
    return uuid, location


def _past_its_deadline(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> str:
    return _due(estate, monkeypatch)[0]


def _emptied_before_its_release(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> str:
    """A table past its deadline whose files are gone, as after a lost bucket, and that was not released."""
    uuid, location = _due(estate, monkeypatch)
    for listed in estate.s3.list_objects_v2(Bucket=estate.bucket, Prefix=f"{_within(location, estate.bucket)}/").get("Contents", []):
        estate.s3.delete_object(Bucket=estate.bucket, Key=listed["Key"])
    return uuid


def _filed_at(estate: _Estate, uuid: str, location: str) -> None:
    """Make the trash record of `uuid` point to `location` and leave the rest of it as it was."""
    seeding.refile_trash(estate.database_url, uuid, location=location)


def _short_of_its_deadline(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> str:
    return _dropped(estate, monkeypatch, grace_days="1")[0]


def _at_a_place_another_tables_row_holds(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> str:
    uuid, _ = _due(estate, monkeypatch)
    _, kept = _dropped(estate, monkeypatch, grace_days="1", name="kept")
    _filed_at(estate, uuid, kept)
    return uuid


def _at_a_place_no_row_holds(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> str:
    uuid, _ = _due(estate, monkeypatch)
    _filed_at(estate, uuid, f"s3://{estate.bucket}/db-unclaimed")
    return uuid


def _purged(uuid: str) -> dict[str, Any]:
    """The body of a request that ends the table's trash record."""
    event = CatalogControlEvent(action="table_purged", object_type="table", object_id=f"table:{uuid}")
    return {"event": event.model_dump(mode="json")}


@pytest.mark.parametrize(
    ("door", "arrange"),
    [
        pytest.param("POST /credentials", _short_of_its_deadline, id="session-short-of-its-deadline"),
        pytest.param("POST /credentials", _past_its_deadline, id="session-before-its-release"),
        pytest.param("POST /credentials", _at_a_place_another_tables_row_holds, id="session-at-another-tables-place"),
        pytest.param("POST /credentials", _at_a_place_no_row_holds, id="session-at-an-unclaimed-place"),
        pytest.param("POST /release", _short_of_its_deadline, id="release-short-of-its-deadline"),
        pytest.param("DELETE ", _short_of_its_deadline, id="end-with-its-bytes"),
        pytest.param("DELETE ", _emptied_before_its_release, id="end-before-its-release"),
    ],
)
def test_a_trash_door_refuses_what_is_not_the_trashs_to_end(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, door: str, arrange: Callable[[_Estate, pytest.MonkeyPatch], str]
) -> None:
    """A table in the trash is released first, which tells the people who lose access, then emptied, then ended.

    A record that points to another table's files must never get a credential for them. Each refusal is counted on the
    table's row.
    """
    uuid = arrange(estate, monkeypatch)
    method, _, act = door.partition(" ")

    refused = estate.client.request(method, f"/management/v1/trash/table/{uuid}{act}", json=_purged(uuid) if method == "DELETE" else None)

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"], _row(estate, uuid)["refusals"]) == (
        409,
        "application/problem+json",
        ErrorCode.INVALID_TABLE_STATE,
        1,
    ), refused.text


def test_a_reclaim_session_deletes_its_tables_bytes_and_nothing_else(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The credential may not even write to the table it empties."""
    uuid, location = _released(estate, monkeypatch)

    vended = estate.client.post(f"/management/v1/trash/table/{uuid}/credentials")

    assert vended.status_code == 200, vended.text
    options = vended.json()["credentials"]["storage_options"]
    policy = json.loads(next(role.policy for role in sts_backends["123456789012"]["aws"].assumed_roles if role.access_key_id == options["aws_access_key_id"]))
    asked = {
        "deletes-its-bytes": ("s3:DeleteObject", f"{_within(location, estate.bucket)}/data/f.lance"),
        "puts-none-of-its-bytes": ("s3:PutObject", f"{_within(location, estate.bucket)}/data/f.lance"),
        "deletes-nothing-on-the-control-root": ("s3:DeleteObject", f"{control_prefixes.NAMESPACE_INDEX}/data/kept.lance"),
        "deletes-no-other-table": ("s3:DeleteObject", f"{_within(estate.location, estate.bucket)}/data/f.lance"),
    }
    granted = {name: permits(policy, action, estate.bucket, key) for name, (action, key) in asked.items()}
    assert granted == {
        "deletes-its-bytes": True,
        "puts-none-of-its-bytes": False,
        "deletes-nothing-on-the-control-root": False,
        "deletes-no-other-table": False,
    }, policy


def test_the_catalog_ends_a_trash_record_whose_place_holds_nothing(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The record goes with the table's row, so the location is free again.

    This catalog announces no control events. It owes none for the purge either, since no stream would ever take it.
    """
    uuid, location = _released(estate, monkeypatch)
    for key in [o["Key"] for o in estate.s3.list_objects_v2(Bucket=estate.bucket, Prefix=f"{_within(location, estate.bucket)}/").get("Contents", [])]:
        estate.s3.delete_object(Bucket=estate.bucket, Key=key)

    ended = estate.client.request("DELETE", f"/management/v1/trash/table/{uuid}", json=_purged(uuid))

    assert (ended.status_code, seeding.read_trash(estate.database_url, uuid), seeding.table_at(estate.database_url, location)) == (200, None, None), ended.text
    with psycopg.connect(estate.database_url) as connection:
        assert connection.execute("SELECT topic, body FROM rask.events_owed WHERE state = 'owed'").fetchall() == []


#: The name of a final manifest, in either of Lance's naming schemes. Only the catalog may write one.
_FINAL_MANIFEST = re.compile(r"/_versions/\d+\.manifest$")


def test_a_writer_lands_rows_with_only_what_its_vend_allows(estate: _Estate) -> None:
    """An append with stock pylance writes every file itself but the final manifest, which the catalog writes."""
    options, policy = estate.vend("write")
    stock = lance_namespace.connect("rest", {"uri": str(estate.client.base_url)})
    before = estate.keys()

    lance.write_dataset(
        _rows([1, 2], blob_bytes=200_000), namespace_client=stock, table_id=["lance_catalog", "db", "pages"], mode="append", storage_options=options
    )

    new = sorted(key for key in estate.keys() - before if key.startswith(f"{_within(estate.location, estate.bucket)}/"))
    finalized = [key for key in new if _FINAL_MANIFEST.search(key)]
    staged_by_the_writer = [key for key in new if key not in finalized]
    assert finalized and not any(permits(policy, "s3:PutObject", estate.bucket, key) for key in finalized), finalized
    assert staged_by_the_writer and all(permits(policy, "s3:PutObject", estate.bucket, key) for key in staged_by_the_writer), staged_by_the_writer
    landed = lance.dataset(estate.location, storage_options=options)
    assert sorted(landed.to_table(columns=["id"]).column("id").to_pylist()) == [0, 1, 2]
