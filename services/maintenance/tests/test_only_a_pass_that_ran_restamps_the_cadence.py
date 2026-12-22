"""A policy says how often a table is maintained, and each pass that ran leaves a stamp from which the next is counted.

A stamp for a skipped pass would put the next one off again and again. A stamp for a refused one would hide the refusal
for a whole interval.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import lance
import psycopg
import pyarrow as pa
import pytest
from pydantic import SecretStr
from tests.postgres_server import PostgresDatabase

from lakehouse.database import SCHEMA
from lakehouse.lancekit.base_refs import normalise
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.expiry import DatasetOpener, DatasetResult, ExpiryPolicy, ExpiryTarget
from maintenance.services.plan import DatasetPlan
from tests import seeding


_POLICY = seeding.policy({"kind": "project", "id": "p1", "buckets": ["b"], "compact_interval_hours": 6})


def _stamps(database_url: str, table_uuid: str) -> list[datetime]:
    """The time of every stamp the table `table_uuid` has."""
    with psycopg.connect(database_url) as connection:
        rows = connection.execute(f"SELECT maintained_at FROM {SCHEMA}.cadence_stamps WHERE object_uuid = %s", (table_uuid,)).fetchall()  # noqa: S608 — the schema is a constant
    return [row[0] for row in rows]


def _refused(target: ExpiryTarget, _policy: ExpiryPolicy, *, opener: DatasetOpener | None = None) -> DatasetResult:
    return DatasetResult(uri=target.uri).refuse("unsupported manifest feature flags: 16", gate="manifest_flags")


@pytest.mark.parametrize(
    ("stamped", "refusal", "skipped", "restamped"),
    [
        pytest.param(True, None, "policy_interval", False, id="inside-the-interval"),
        pytest.param(False, None, None, True, id="never-stamped"),
        pytest.param(False, _refused, None, False, id="refused"),
    ],
)
def test_only_a_pass_that_ran_restamps_the_cadence(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    maintain_one: Callable[..., DatasetResult],
    catalog_database: PostgresDatabase,
    stamped: bool,
    refusal: Callable[..., DatasetResult] | None,
    skipped: str | None,
    restamped: bool,
) -> None:
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"id": pa.array([1], pa.int64())}), uri)
    table_uuid = str(uuid4())
    seeding.put_table(catalog_database.url, table_uuid, name="db$t", location=normalise(uri))
    before = datetime.now(UTC) - timedelta(hours=1)
    if stamped:
        seeding.put_cadence_stamp(catalog_database.url, _POLICY, table_uuid=table_uuid, uri=uri, at=before)
    if refusal is not None:
        monkeypatch.setattr(table_pass, "expire_versions", refusal)
    settings = MaintenanceSettings(s3_bucket="b", s3_secret_access_key=SecretStr("unit"))

    result = maintain_one(uri, settings, plan=DatasetPlan(policy=_POLICY))

    stamps = _stamps(catalog_database.url, table_uuid)
    assert result.skipped == skipped, result
    assert (stamps != ([before] if stamped else [])) == restamped, f"the cadence stamps read {stamps} after a {skipped or 'completed'} pass"
