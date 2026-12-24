"""The session vended to purge one trashed table deletes that table's bytes on RustFS, and nothing else.

Maintenance may write nothing itself, so the catalog vends it a session under the policy that `ReclaimScope` writes. Only
a real store shows whether that policy allows each call the purge makes, since moto enforces none. The catalog's doors are
stood in for.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import boto3
import httpx
import lance
import pyarrow as pa
import pytest
import respx
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, SecretStr
from throwaway_rustfs import ThrowawayStore, admin, canned_policy, s3_client

from catalog.core.vending import ReclaimScope
from lakehouse.database import Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services.purge import purge_expired_trash
from maintenance.services.reconcile import CATEGORIES, ReconcileReport
from tests import seeding
from tests.postgres_server import PostgresDatabase


pytestmark = pytest.mark.rustfs_provisioning

CATALOG = "http://catalog.test"
#: An object on the control root, under no table's location.
_CONTROL_OBJECT = "__manifest/kept.json"


class _Reclaim(BaseModel):
    """One trashed table whose purge is due, the session vended for it, and what lies beside it on the store."""

    model_config = ConfigDict(frozen=True)

    store: ThrowawayStore
    control: str
    data: str
    table: str
    uuid: str
    #: Percent-encoded, as the catalog answers it.
    location: str
    control_object: str
    #: The parent's key pair. The purge's own reads are signed with it, so they reach more here than maintenance's own
    #: identity would.
    parent: tuple[str, str]
    #: The vended session's key, secret and token.
    issued: tuple[str, str, str]

    def keys(self, bucket: str) -> set[str]:
        listed = s3_client(self.store, *self.parent).list_objects_v2(Bucket=bucket)
        return {str(item["Key"]) for item in listed.get("Contents", [])}

    def settings(self) -> MaintenanceSettings:
        """Maintenance's settings on this store, with the purge on and the stand-in catalog to ask."""
        return MaintenanceSettings.model_validate(
            {
                "s3_endpoint": self.store.endpoint,
                "s3_access_key_id": self.parent[0],
                "s3_secret_access_key": self.parent[1],
                "s3_bucket": self.control,
                "control_root": f"s3://{self.control}",
                "trash_purge_enabled": True,
                "catalog_url": CATALOG,
            }
        )


def _options(store: ThrowawayStore, access_key: str, secret_key: str, session_token: str | None = None) -> StorageOptions:
    key_pair = S3KeyPair(access_key_id=access_key, secret_access_key=SecretStr(secret_key), session_token=SecretStr(session_token) if session_token else None)
    return lance_storage_options(store.endpoint, key_pair, "us-east-1")


def _sts(store: ThrowawayStore, access_key: str, secret_key: str):  # noqa: ANN202 — boto3's client type is generated at runtime
    return boto3.client("sts", endpoint_url=store.endpoint, aws_access_key_id=access_key, aws_secret_access_key=secret_key, region_name="us-east-1")


@pytest.fixture
def reclaim(rustfs_store: ThrowawayStore, postgres_database: PostgresDatabase) -> _Reclaim:
    suffix = uuid.uuid4().hex[:8]
    control, data = f"ctl-{suffix}", f"data-{suffix}"
    root = s3_client(rustfs_store, rustfs_store.root_access_key, rustfs_store.root_secret())
    for bucket in (control, data):
        root.create_bucket(Bucket=bucket)
    parent, secret, policy = f"reclaimer{suffix}", uuid.uuid4().hex, f"rask-reclaim-parent-{suffix}"
    store_admin = admin(rustfs_store)
    store_admin.put("add-canned-policy", {"name": policy}, canned_policy("catalog").encode())
    store_admin.put("add-user", {"accessKey": parent}, json.dumps({"secretKey": secret, "status": "enabled"}).encode())
    store_admin.put("set-user-or-group-policy", {"policyName": policy, "userOrGroup": parent, "isGroup": "false"}, b"")
    own = _options(rustfs_store, parent, secret)
    rows = pa.table({"id": pa.array([1, 2], pa.int64())})
    # The name needs an escape, so the table's data and its reservation marker lie under two spellings of its location.
    name = f"räk{suffix}"
    lance.write_dataset(rows, f"s3://{data}/ns/{name}", storage_options=own.in_clear())
    lance.write_dataset(rows, f"s3://{data}/ns/sibling", storage_options=own.in_clear())
    location = f"s3://{data}/ns/{quote(name)}"
    s3_client(rustfs_store, parent, secret).put_object(Bucket=data, Key=f"ns/{quote(name)}/.lance-reserved", Body=b"")
    table_uuid = str(uuid.uuid4())
    past = datetime.now(UTC) - timedelta(days=2)
    # The purge takes only a drop that the catalog has released.
    released_at = datetime.now(UTC) - timedelta(minutes=1)
    seeding.put_trash(
        postgres_database.url,
        table_uuid,
        name=f"lance_catalog$ns${name}",
        location=location,
        dropped_at=past,
        deadline=past + timedelta(days=1),
        released_at=released_at,
    )
    s3_client(rustfs_store, parent, secret).put_object(Bucket=control, Key=_CONTROL_OBJECT, Body=b"{}")
    scope = ReclaimScope(location=location)
    issued = _sts(rustfs_store, parent, secret).assume_role(
        RoleArn="arn:aws:iam::123456789012:role/reclaim",
        RoleSessionName="reclaim",
        Policy=json.dumps(scope.policy(), separators=(",", ":")),
        DurationSeconds=900,
    )["Credentials"]
    return _Reclaim(
        store=rustfs_store,
        control=control,
        data=data,
        table=f"lance_catalog$ns${name}",
        uuid=table_uuid,
        location=location,
        control_object=_CONTROL_OBJECT,
        parent=(parent, secret),
        issued=(issued["AccessKeyId"], issued["SecretAccessKey"], issued["SessionToken"]),
    )


def _clean_report() -> ReconcileReport:
    return ReconcileReport(
        checked_at=datetime.now(UTC).isoformat(),
        counts=dict.fromkeys(CATEGORIES, 0),
        total=0,
    )


def test_the_purge_deletes_a_trashed_tables_bytes_under_its_reclaim_session(
    reclaim: _Reclaim, maintenance_database: Database, postgres_database: PostgresDatabase
) -> None:
    vended = {"mode": "direct", "credentials": {"storage_options": _options(reclaim.store, *reclaim.issued).in_clear()}}

    def _ended(_request: httpx.Request) -> httpx.Response:
        # The catalog deletes the table's row when it ends the table.
        seeding.end_trash(postgres_database.url, reclaim.uuid)
        return httpx.Response(200, json={"tuples_revoked": 0})

    with respx.mock() as door:
        door.post(f"{CATALOG}/management/v1/trash/table/{reclaim.uuid}/credentials").mock(return_value=httpx.Response(200, json=vended))
        door.delete(f"{CATALOG}/management/v1/trash/table/{reclaim.uuid}").mock(side_effect=_ended)
        out = asyncio.run(
            purge_expired_trash(
                reclaim.settings(),
                database=maintenance_database,
                report=_clean_report(),
                control=NoopControlEmitter(),
                data_roots={f"s3://{reclaim.data}"},
            )
        )

    assert (out.refused, [purged.id for purged in out.purged]) == ([], [reclaim.table]), out
    assert {key for key in reclaim.keys(reclaim.data) if not key.startswith("ns/sibling/")} == set(), "the purge left the table's bytes"
    assert any(key.startswith("ns/sibling/_versions/") for key in reclaim.keys(reclaim.data)), "the purge reached the sibling table"
    assert reclaim.keys(reclaim.control) == {reclaim.control_object}, "the reclaim reached the control root"


@pytest.mark.parametrize(
    ("place", "key"),
    [
        pytest.param("data", "ns/sibling/_versions/1.manifest", id="another-tables-bytes"),
        pytest.param("control", _CONTROL_OBJECT, id="an-object-on-the-control-root"),
    ],
)
def test_a_reclaim_session_is_refused_a_delete_outside_its_tables_bytes(reclaim: _Reclaim, place: str, key: str) -> None:
    client = s3_client(reclaim.store, *reclaim.issued)

    with pytest.raises(ClientError) as refused:
        client.delete_object(Bucket=reclaim.data if place == "data" else reclaim.control, Key=key)

    assert refused.value.response["Error"]["Code"] == "AccessDenied"
