"""What the maintenance policy governing a table says to do with one of its datasets: retention, cadence, and which work may be due.

One policy supplies every setting; one it leaves unset takes the default, never another policy's value.
"""

import logging
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from lance_namespace import LanceNamespaceError
from pydantic import BaseModel

from lakehouse.records import maintenance_policies
from lakehouse.records.maintenance_policies import PolicyRecord
from maintenance.services.due import DueQuestion
from maintenance.services.expiry import ExpiryPolicy, Skip


if TYPE_CHECKING:
    from lakehouse.database import Database


log = logging.getLogger(__name__)


class DatasetPlan(BaseModel):
    """What the governing policy says to do with one dataset in this pass."""

    #: Why this pass leaves the dataset alone, or `None` to maintain it.
    skipped: Skip | None = None
    #: The governing policy, or `None` for the defaults.
    policy: PolicyRecord | None = None
    older_than: timedelta | None = None
    retain_versions: int | None = None
    cleanup_enabled: bool = True
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    target_rows_per_fragment: int | None = None

    def expiry_policy(self, *, min_reclaimable: int, readable_for: timedelta) -> ExpiryPolicy:
        return ExpiryPolicy(
            older_than=self.older_than,
            retain_versions=self.retain_versions,
            cleanup_enabled=self.cleanup_enabled,
            min_reclaimable=min_reclaimable,
            readable_for=readable_for,
        )

    def due_question(self, *, table: str, uuid: str, location: str) -> DueQuestion:
        return DueQuestion(
            table=table,
            uuid=uuid,
            location=location,
            policy=self._winner(table),
            compact_enabled=self.compact_enabled,
            optimize_indices_enabled=self.optimize_indices_enabled,
            target_rows_per_fragment=self.target_rows_per_fragment,
        )

    def _winner(self, table: str) -> str | None:
        """The object the governing policy is set on, by name; the table's own under the name the table has now."""
        if self.policy is None:
            return None
        if self.policy.kind == "table":
            return table
        return self.policy.id or None


def plan_from_policy(policy: PolicyRecord | None, *, older_than: timedelta) -> DatasetPlan:
    """The plan `policy` makes, or the defaults' with none; `older_than` is the default retention."""
    if policy is None:
        return DatasetPlan(older_than=older_than)
    settings = policy.settings
    return DatasetPlan(
        policy=policy,
        older_than=settings.age_bound(default=older_than),
        retain_versions=settings.retain_versions,
        cleanup_enabled=settings.cleanup_enabled,
        compact_enabled=settings.compact_enabled,
        optimize_indices_enabled=settings.optimize_indices_enabled,
        target_rows_per_fragment=settings.target_rows_per_fragment,
    )


class PlanContext(BaseModel):
    """What one dataset's plan is made of: the policy that governs its table, the pass's clock, and the default retention."""

    #: `None` for the defaults.
    policy: PolicyRecord | None
    now: datetime
    older_than: timedelta


def resolve_plan(context: PlanContext) -> DatasetPlan:
    """The plan of a table's datasets, without the cadence."""
    return plan_from_policy(context.policy, older_than=context.older_than)


def last_maintained(policy: PolicyRecord, *, database: Database, table_uuid: str, uri: str) -> datetime | None:
    """When a pass last maintained this dataset under `policy`, or `None` when none did.

    A stamp that cannot be read is logged and answered `None`, so the dataset is maintained now: reading it as recent
    would stop maintenance for as long as the reads fail.
    """
    try:
        return database.read_blocking(partial(maintenance_policies.last_stamp, record=policy, table_uuid=table_uuid, uri=uri))
    except LanceNamespaceError as exc:
        log.warning("compaction_policy_state_unreadable", extra={"policy": policy.id, "uri": uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return None


def cadence_skip(policy: PolicyRecord, *, database: Database, table_uuid: str, uri: str, now: datetime) -> Skip | None:
    """`policy_interval` while the policy's `compact_interval_hours` has not elapsed since this dataset's stamp."""
    interval = policy.settings.compact_interval_hours
    if interval is None:
        return None
    stamped = last_maintained(policy, database=database, table_uuid=table_uuid, uri=uri)
    return "policy_interval" if stamped is not None and now - stamped < timedelta(hours=interval) else None
