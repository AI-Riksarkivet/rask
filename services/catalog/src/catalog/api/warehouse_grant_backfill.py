"""Brings the maintenance grants of every existing warehouse in line with the current settings, when the catalog starts.

A warehouse gets these grants when it is created, so one made before `LANCE_FGA_MAINTAINERS` changed lacks the new account,
and maintenance could not work on it. Every replica runs this at the same time, so each write must be safe to repeat.
"""

import logging
from typing import TYPE_CHECKING

from opentelemetry import metrics

from catalog.api.authz import warehouse_grants
from lakehouse.process.turns import turn_failed
from lakehouse.records.warehouse_records import standing_warehouses


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient

    from catalog.core.config import Settings
    from lakehouse.database import Database


log = logging.getLogger(__name__)

#: Who the audit trail names for each tuple written here.
ACTOR = "system:warehouse-grant-backfill"

_failed = metrics.get_meter("lance.catalog").create_counter(
    "catalog.warehouse_grant_backfill.failed",
    unit="{warehouse}",
    description="Warehouses whose grants the catalog's boot backfill could not converge, each left as it was until the next boot.",
)


async def backfill(settings: Settings, client: OpenFgaClient | None, *, database: Database) -> tuple[int, int, list[str]]:
    """Write the grants each warehouse lacks, and revoke those the release's own accounts should not hold.

    Returns:
        The number of warehouses, the number of tuples written or revoked, and a message for each warehouse that failed.
        Nothing is done while authorization is off or no maintenance account is set.

    Raises:
        RuntimeError: Authorization is on and there is no client.
    """
    if not settings.fga_enabled:
        log.info("warehouse_grant_backfill_skipped", extra={"reason": "fga_disabled"})
        return (0, 0, [])
    if client is None:
        raise RuntimeError("authorization is on and the lifespan wired no OpenFGA client")
    if not (settings.fga_maintainers or settings.own_accounts):
        log.info("warehouse_grant_backfill_skipped", extra={"reason": "nothing_declared"})
        return (0, 0, [])
    async with database.reading() as session:
        records = await standing_warehouses(session)
    seen = written = 0
    failures: list[str] = []
    for record in records:
        warehouse_id, project = record.id, record.project
        seen += 1
        try:
            written += await warehouse_grants.converge_warehouse_grants(client, settings, warehouse_id=warehouse_id, project=project, actor=ACTOR)
        except Exception as exc:
            # One warehouse's failure must not keep the others from being repaired.
            failures.append(f"{warehouse_id}: {exc}")
            _failed.add(1)
            log.warning("warehouse_grant_backfill_failed", extra={"warehouse": warehouse_id, "error": str(exc)}, exc_info=exc)
            turn_failed(type(exc))
    return (seen, written, failures)
