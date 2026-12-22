"""Maintenance can read from RustFS which buckets send their change events, under the policy the chart gives it.

Without `s3:GetBucketNotification` in that policy RustFS refuses the read, and maintenance would find every bucket unknown.
Run by `make rustfs-provisioning`, whose store has a notify target: RustFS takes no event configuration without one.
"""

import json
import secrets
import uuid
from pathlib import Path

import pytest
from pydantic import SecretStr
from throwaway_rustfs import ThrowawayStore, admin, canned_policy, s3_client

from lakehouse.database import Database
from maintenance.core.config import MaintenanceSettings
from maintenance.services.bucket_events import report_bucket_events
from tests import seeding
from tests.postgres_server import PostgresDatabase


pytestmark = pytest.mark.rustfs_provisioning

#: What the development store's fixture puts on each bucket (`deploy/fixtures/rustfs`, `bucket-events.yaml`).
_FIXTURE_CONFIGURATION = {"QueueConfigurations": [{"Id": "store-events", "QueueArn": "arn:rustfs:sqs::primary:nats", "Events": ["s3:ObjectCreated:*"]}]}


def test_the_store_answers_maintenance_which_buckets_send_store_events(
    rustfs_store: ThrowawayStore, tmp_path: Path, postgres_database: PostgresDatabase, maintenance_database: Database
) -> None:
    suffix = uuid.uuid4().hex[:8]
    configured, unconfigured = f"events-on-{suffix}", f"events-off-{suffix}"
    root = s3_client(rustfs_store, rustfs_store.root_access_key, rustfs_store.root_secret())
    for bucket in (configured, unconfigured):
        root.create_bucket(Bucket=bucket)
    root.put_bucket_notification_configuration(Bucket=configured, NotificationConfiguration=_FIXTURE_CONFIGURATION)
    user, secret = f"maintenance-{suffix}", secrets.token_hex(16)
    store_admin = admin(rustfs_store)
    store_admin.put("add-canned-policy", {"name": f"rask-test-maintenance-{suffix}"}, canned_policy("maintenance").encode())
    store_admin.put("add-user", {"accessKey": user}, json.dumps({"secretKey": secret, "status": "enabled"}).encode())
    store_admin.put("set-user-or-group-policy", {"policyName": f"rask-test-maintenance-{suffix}", "userOrGroup": user, "isGroup": "false"}, b"")
    seeding.put_warehouse(postgres_database.url, {"id": "w", "bucket": unconfigured, "project": "acme"})
    settings = MaintenanceSettings.model_validate(
        {
            "MAINTENANCE_S3_BUCKET": configured,
            "MAINTENANCE_S3_ENDPOINT": rustfs_store.endpoint,
            "MAINTENANCE_S3_ACCESS_KEY_ID": user,
            "MAINTENANCE_S3_SECRET_ACCESS_KEY": SecretStr(secret),
            "MAINTENANCE_CONTROL_ROOT": str(tmp_path),
        }
    )

    report = report_bucket_events(settings, maintenance_database)

    assert report is not None and (report.without, report.unknown) == ([unconfigured], [])
