"""Old versions of a table are not deleted while somebody writes a tag or a branch, or changes what may be deleted.

Lance's cleanup reads the tags and branches once, when it starts, so one written while it runs can name a version that
is then deleted. Whoever writes a tag or a branch, and whoever deletes versions, therefore first takes a hold on the
table's history, a row in the catalog's database.
"""

import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import boto3
import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import history_holds, maintenance_due
from lakehouse.records.history_holds import HistoryWork, TableHistory
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.due import TableIds
from maintenance.services.expiry import DatasetResult
from maintenance.services.naming import policy_owners
from maintenance.services.plan import PlanContext
from tests import seeding
from tests.ended_traces import ended_traces
from tests.integration.maintenance_vend_doors import CATALOG_URL, described_by, maintain_tier_door
from tests.postgres_server import PostgresDatabase


TABLE = "lance_catalog$db$t"


class _Estate:
    """The catalog on a bucket of the test's own, with one table of three versions."""

    def __init__(self, url: str, client: TestClient, bucket: str, database: Database) -> None:
        self.url = url
        self.database = database
        self.client = client
        self.root = f"s3://{bucket}"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        for start, mode in ((0, None), (3, "overwrite"), (6, "overwrite")):
            params = {"mode": mode} if mode else {}
            rows = encode_arrow_stream(pa.table({"id": pa.array(range(start, start + 3), pa.int64())}))
            answer = client.post(f"/v1/table/{quote(TABLE, safe='$')}/create", params=params, content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
            assert answer.status_code == 200, answer.text
            self.location = str(answer.json()["location"])
        described = client.post(f"/v1/table/{quote(TABLE, safe='$')}/describe", json={})
        assert described.status_code == 200, described.text
        self.table_uuid = str(described.json()["properties"][UUID_PROPERTY])

    def versions(self) -> list[int]:
        return [int(version["version"]) for version in lance.dataset(self.location, storage_options=self.key.in_clear()).versions()]

    def swept(self, policy: dict[str, object] | None = None, *, location_of: Callable[[str], str] | None = None) -> DatasetResult:
        """Runs maintenance's pass on the table, which may delete every version but the current one.

        Args:
            policy: The maintenance policy the pass is planned under.
            location_of: Called when the pass asks for its credential, and returns the table's location. A test uses it to
                change something in the middle of the pass.
        """
        now = datetime.now(UTC)
        described = {name: self.client.post(f"/v1/namespace/{name}/describe", json={}) for name in ("lance_catalog", "lance_catalog$db")}
        assert [answer.status_code for answer in described.values()] == [200, 200], [answer.text for answer in described.values()]
        settings = MaintenanceSettings.model_validate(
            {
                "s3_endpoint": self.url,
                "s3_access_key_id": "test",
                "s3_secret_access_key": "test",
                "s3_bucket": self.root.removeprefix("s3://"),
                "control_root": self.root,
                "min_versions_to_expire": 1,
                "catalog_url": CATALOG_URL,
            }
        )
        ids = TableIds(
            by_location={normalise(self.location): TABLE},
            namespace_uuids={name: str(answer.json()["properties"][UUID_PROPERTY]) for name, answer in described.items()},
        )
        readings = table_pass.PassReadings(
            table_ids=ids,
            context=PlanContext(policy=seeding.policy(policy) if policy is not None else None, now=now, older_than=timedelta(0)),
            table=TABLE,
            owners=policy_owners(ids, TABLE, database=self.database),
            database=self.database,
        )
        with maintain_tier_door(location_of or described_by(self.client)):
            return table_pass.maintain_dataset(self.location, readings=readings, settings=settings)


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database) -> Iterator[_Estate]:
    bucket = f"refs-{uuid.uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=bucket)
    for name, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(name, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield _Estate(moto_url, client, bucket, maintenance_database)
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("reclaim", "held_by"),
    [
        pytest.param("maintenance/run", HistoryWork.REFS, id="maintenance/run-under-a-ref-write"),
        pytest.param("version/delete", HistoryWork.REFS, id="version/delete-under-a-ref-write"),
        pytest.param("the-sweep", HistoryWork.REFS, id="the-sweep-under-a-ref-write"),
        pytest.param("version/delete", HistoryWork.HIDDEN, id="version/delete-under-hidden-branch-work"),
    ],
)
def test_no_reclaim_deletes_a_version_while_a_ref_write_holds_the_tables_history(
    estate: _Estate, catalog_pool: Database, reclaim: str, held_by: HistoryWork
) -> None:
    versions = estate.versions()
    assert versions == [1, 2, 3], "precondition: a create and two overwrites"
    TableHistory(database=catalog_pool, table_uuid=estate.table_uuid).take(held_by)

    match reclaim:
        case "maintenance/run":
            answer = estate.client.post(f"/management/v1/table/{quote(TABLE, safe='$')}/maintenance/run", json={"retain_versions": 1})
            assert (answer.status_code, answer.json().get("code")) == (409, 14), answer.text
        case "version/delete":
            answer = estate.client.post(f"/v1/table/{quote(TABLE, safe='$')}/version/delete", json={"ranges": [{"start_version": 1, "end_version": 3}]})
            assert (answer.status_code, answer.json().get("code")) == (409, 14), answer.text
        case _:
            result = estate.swept()
            assert (result.skipped, result.error, result.old_versions_removed) == ("history_fenced", None, 0), result

    assert estate.versions() == versions, f"{reclaim} deleted versions while a ref write held the table's history"


def _past_the_holds_first_take(estate: _Estate, database_url: str) -> None:
    """Waits until the hold as first taken has run out by the database's clock, which is the clock that judges it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        taken = connection.execute("SELECT taken_at FROM rask.history_holds WHERE table_uuid = %s AND work = 'reclaim'", (estate.table_uuid,)).fetchone()
        assert taken is not None, "precondition: the reclaim holds the table's history"
        deadline = time.monotonic() + 30
        while (passed := connection.execute("SELECT clock_timestamp() > %s", (taken[0] + history_holds.HOLD,)).fetchone()) is None or not passed[0]:
            assert time.monotonic() < deadline, "the database's clock did not pass the first take's hold"
            time.sleep(0.2)


def test_a_reclaim_that_outlasts_one_hold_refuses_a_tag_on_a_version_it_deletes(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """A pass may run for longer than a hold lasts, so it has to renew its hold for as long as it deletes, each time in the
    pass's own trace.

    A hold lasts two seconds here, and the tag is asked for after that and before the deletion.
    """
    monkeypatch.setattr(history_holds, "HOLD", timedelta(seconds=2))
    asked: list[tuple[int, int | None]] = []
    real_cleanup = lance.LanceDataset.cleanup_old_versions

    def _a_cleanup_past_its_first_hold(ds: lance.LanceDataset, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _past_the_holds_first_take(estate, catalog_database.url)
        answer = estate.client.post(f"/v1/table/{quote(TABLE, safe='$')}/tags/create", json={"tag": "kept", "version": 1})
        asked.append((answer.status_code, answer.json().get("code")))
        return real_cleanup(ds, *args, **kwargs)

    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _a_cleanup_past_its_first_hold)

    with ended_traces() as traces:
        result = estate.swept()

    assert (asked, result.error, result.old_versions_removed) == ([(409, 14)], None, 2), result
    assert "kept" not in lance.dataset(estate.location, storage_options=estate.key.in_clear()).tags.list()
    (of_the_pass,) = [root for root in traces.roots() if root.name == "maintenance.expire_versions"]
    assert (bool(_renewals(traces.under(of_the_pass))), _renewals(traces.roots())) == (True, [])


def _renewals(spans: list[ReadableSpan]) -> list[ReadableSpan]:
    """The spans of the statements that renewed a hold."""
    return [span for span in spans if str((span.attributes or {}).get("db.statement")).startswith("UPDATE rask.history_holds")]


@pytest.mark.parametrize("kept_by", [{"cleanup_enabled": False}, {"retention_days": 30}], ids=["a-hold", "a-longer-retention"])
def test_a_pass_reclaims_nothing_under_a_policy_that_changed_while_it_ran(estate: _Estate, kept_by: dict[str, object]) -> None:
    """Somebody asks to keep the versions after the pass has made its plan. The pass must look again before it deletes."""
    versions = estate.versions()
    described = described_by(estate.client)

    def _vended_then_kept(table: str) -> str:
        location = described(table)
        answer = estate.client.post(f"/management/v1/table/{quote(TABLE, safe='$')}/policy/set", json=kept_by)
        assert answer.status_code == 200, answer.text
        return location

    result = estate.swept(location_of=_vended_then_kept)

    assert (estate.versions(), result.skipped, result.error) == (versions, "policy_changed", None)


def test_a_table_dropped_after_its_pass_read_the_trash_is_not_reclaimed(estate: _Estate, catalog_database: PostgresDatabase) -> None:
    """A dropped table can be brought back, and then with all its versions. The pass must look at the trash again before
    it deletes, take the table off the list of due work, and not count itself as the policy's last run."""
    for start in (10, 20):
        rows = encode_arrow_stream(pa.table({"id": pa.array(range(start, start + 3), pa.int64())}))
        answer = estate.client.post(f"/v1/table/{quote(TABLE, safe='$')}/insert", content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
    versions = estate.versions()
    policy: dict[str, object] = {"kind": "table", "id": TABLE, "uuid": estate.table_uuid, "compact_enabled": True, "compact_interval_hours": 24}
    stale = maintenance_due.DueRecord(table=TABLE, uuid=estate.table_uuid, location=estate.location, version=1, evaluated_at=datetime.now(UTC))
    seeding.put_due(catalog_database.url, stale)
    described = described_by(estate.client)

    def _vended_then_dropped(table: str) -> str:
        location = described(table)
        seeding.put_trash(catalog_database.url, estate.table_uuid, name=TABLE, location=estate.location)
        return location

    result = estate.swept(policy, location_of=_vended_then_dropped)

    assert (result.trashed, result.error, result.old_versions_removed, estate.versions()) == (estate.table_uuid, None, 0, versions)
    stamped = seeding.read_cadence_stamp(catalog_database.url, table_uuid=estate.table_uuid, uri=estate.location)
    assert (seeding.read_due(catalog_database.url, estate.table_uuid), stamped) == (None, None)
