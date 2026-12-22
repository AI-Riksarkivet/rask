"""Asks the store whether each governed bucket is configured to send its object writes as store events.

A configured bucket is no proof of delivery: RustFS 1.0.3 accepts a rule naming a target it does not have and answers it
back as configured. The read needs the action `s3:GetBucketNotification` on the bucket itself.
"""

import logging
from typing import TYPE_CHECKING, Final

from botocore.exceptions import BotoCoreError, ClientError  # noqa: TID251 - every client failure means one thing here: the bucket is unknown
from lance_namespace import LanceNamespaceError
from pydantic import BaseModel, Field

from lakehouse.database import Database
from lakehouse.records import warehouse_records
from lakehouse.storage.credential import StoreCredentialUnavailableError
from lakehouse.storage.options import object_client
from maintenance.core.config import MaintenanceStore
from maintenance.core.metrics import record_store_event_bucket_checked


if TYPE_CHECKING:
    from mypy_boto3_s3.type_defs import NotificationConfigurationResponseTypeDef


log = logging.getLogger(__name__)

#: Covers a multipart upload's completion and a copy too.
_EVERY_WRITE: Final = "s3:ObjectCreated:*"


class BucketEventsReport(BaseModel):
    """The governed buckets with no rule for every object write, and those the store did not answer about."""

    without: list[str] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)


def covers_every_write(configuration: NotificationConfigurationResponseTypeDef) -> bool:
    """Whether one rule sends every object write of the whole bucket, with no key filter narrowing it."""
    rules = [
        *(configuration.get("QueueConfigurations") or []),
        *(configuration.get("TopicConfigurations") or []),
        *(configuration.get("LambdaFunctionConfigurations") or []),
    ]
    for rule in rules:
        filtered = ((rule.get("Filter") or {}).get("Key") or {}).get("FilterRules")
        if _EVERY_WRITE in (rule.get("Events") or []) and not filtered:
            return True
    return False


def report_bucket_events(settings: MaintenanceStore, database: Database) -> BucketEventsReport | None:
    """Log and count every governed bucket by whether it sends its object writes. Blocking.

    Returns:
        The buckets without a rule and the unknown ones, or `None`, with nothing counted, when the governed set itself
        cannot be read: a count over part of the set would read as fewer buckets missing their events.
    """
    try:
        options = settings.storage_options()
        records = database.read_blocking(warehouse_records.standing_warehouses)
    except (LanceNamespaceError, StoreCredentialUnavailableError) as exc:
        log.warning("maintenance_bucket_store_events_unchecked", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
        return None
    # A root may carry a key prefix and several may share a bucket, while the configuration is the bucket's.
    roots = (*settings.sweep_buckets, *warehouse_records.maintainable_buckets(records))
    buckets = sorted({root.partition("/")[0] for root in roots})
    client = object_client(options)
    report = BucketEventsReport()
    try:
        for bucket in buckets:
            try:
                configuration = client.get_bucket_notification_configuration(Bucket=bucket)
            except (ClientError, BotoCoreError) as exc:
                log.warning("maintenance_bucket_store_events_unknown", extra={"bucket": bucket, "error": f"{type(exc).__name__}: {exc}"[:300]})
                report.unknown.append(bucket)
                record_store_event_bucket_checked(outcome="unknown")
                continue
            if not covers_every_write(configuration):
                log.warning("maintenance_bucket_without_store_events", extra={"bucket": bucket})
                report.without.append(bucket)
                record_store_event_bucket_checked(outcome="without")
                continue
            record_store_event_bucket_checked(outcome="configured")
    finally:
        client.close()
    return report
