"""The purge deletes the files of a dropped table once the time to undrop it is over, and nothing brings them back.

It runs on real tables here, and only the catalog's trash doors are faked.
"""

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import psycopg
import pyarrow as pa
import pytest
import respx
from lance_namespace import (
    CreateNamespaceRequest,
    CreateTableRequest,
    DeregisterTableRequest,
    DescribeTableRequest,
    DropNamespaceRequest,
    RegisterTableRequest,
    ServiceUnavailableError,
    connect,
)
from psycopg import sql
from pydantic import SecretStr
from tests.exported_points import Exported
from tests.integration.maintenance_vend_doors import CATALOG_URL, end_door, trash_doors
from tests.postgres_server import ROLES, PostgresDatabase

from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import SCHEMA, Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.maintenance_doors import TrashEndRequest, TrashRefusalRequest
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import base_registry, trash
from lakehouse.storage.errors import StoreRefusedError
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services import purge as mod
from maintenance.services import trash_release
from maintenance.services.reconcile import CATEGORIES, CategoryUnavailable, IncompleteScan, ReconcileReport
from tests import seeding


_NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
_ORDERS_UUID = "0b6f7c1e-5a2d-4c8e-9f31-6d2a4e7b9c10"
_TEAM_UUID = "7e3a9d42-1b6c-4f05-8a27-c94d0e5b3f68"
_T_UUID = "c2d81f5a-93e4-4b7d-a610-5f8e2b4c7d93"
_GONE_UUID = "4a9c6e13-d72b-4f80-b5e1-28c7a3f0d6e4"
_ARCHIVE_UUID = "e815b3d7-6f2a-4c94-9d08-b1a7c5e2f3a6"


def _unarmed(tmp_path: Path, **over: Any) -> MaintenanceSettings:
    """Settings that say nothing about the purge."""
    base: dict[str, Any] = {
        "s3_bucket": "lance-catalog",
        "s3_secret_access_key": SecretStr("unit"),
        "control_root": f"file://{tmp_path / 'control'}",
        "catalog_url": CATALOG_URL,
    }
    return MaintenanceSettings(**{**base, **over})


def _settings(tmp_path: Path, **over: Any) -> MaintenanceSettings:
    """Those settings with the purge turned on."""
    return _unarmed(tmp_path, **{"trash_purge_enabled": True, **over})


@pytest.fixture(autouse=True)
def doors(catalog_database: PostgresDatabase) -> Iterator[respx.MockRouter]:
    """The catalog's trash doors on this test's database. They do what they are asked for any object."""
    with trash_doors(catalog_database.url) as router:
        yield router


def _clean_report() -> ReconcileReport:
    """A drift report with every category checked and empty, without which the purge does not run."""
    return ReconcileReport(checked_at=_NOW.isoformat(), counts=dict.fromkeys(CATEGORIES, 0), total=0)


class _Estate:
    """Lance tables in a local directory, and the catalog's database, which holds their trash records."""

    def __init__(self, tmp_path: Path, database: Database, catalog_database: PostgresDatabase) -> None:
        self.tmp_path = tmp_path
        self.database = database
        self.database_url = catalog_database.url
        self.data = tmp_path / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.control_root = f"file://{tmp_path / 'control'}"
        self.data_root = f"file://{self.data}"
        self.ns = connect("dir", {"root": str(self.data)})

    def create_table(self, *segments: str) -> str:
        """Create a table and return its location."""
        if len(segments) > 1:
            with_parent = list(segments[:-1])
            for depth in range(1, len(with_parent) + 1):
                # An earlier table of the test may have made it already.
                with suppress(Exception):
                    self.ns.create_namespace(CreateNamespaceRequest(id=with_parent[:depth]))
        self.ns.create_table(CreateTableRequest(id=list(segments)), encode_arrow_stream(pa.table({"a": pa.array([1, 2, 3])})))
        return str(self.ns.describe_table(DescribeTableRequest(id=list(segments))).location)

    def drop_recoverably(
        self,
        *segments: str,
        grace_days: int = 7,
        dropped_at: datetime | None = None,
        uuid: str | None = None,
        namespace_uuid: str | None = None,
        released: bool = True,
    ) -> tuple[str, str]:
        """Drop a new table as the catalog does: deregister it, keep its files, and write a trash record.

        Returns the table's id and location. The record has expired unless `dropped_at` is recent.
        """
        location = self.create_table(*segments)
        self.ns.deregister_table(DeregisterTableRequest(id=list(segments)))
        canonical = "$".join(segments)
        minted = uuid or str(uuid4())
        self.put_record(
            canonical, uuid=minted, location=location, grace_days=grace_days, dropped_at=dropped_at, namespace_uuid=namespace_uuid, released=released
        )
        return canonical, location

    def reregister(self, *segments: str, location: str) -> None:
        """Register the dropped table again at its location, as an undrop does."""
        self.ns.register_table(RegisterTableRequest(id=list(segments), location=location.rstrip("/").rsplit("/", 1)[-1]))

    def put_record(  # noqa: PLR0913 — the row's own columns
        self,
        canonical: str,
        *,
        location: str,
        uuid: str | None = None,
        grace_days: int = 7,
        dropped_at: datetime | None = None,
        kind: trash.TrashKind = "table",
        properties: dict[str, str] | None = None,
        namespace_uuid: str | None = None,
        released: bool = True,
    ) -> str:
        """Write the trash record of an object, by default dropped thirty days ago and released, and return its uuid."""
        minted = uuid or str(uuid4())
        dropped = dropped_at or (datetime.now(UTC) - timedelta(days=30))
        seeding.put_trash(
            self.database_url,
            minted,
            name=canonical,
            kind=kind,
            location=location or None,
            dropped_by="user:alice",
            dropped_at=dropped,
            deadline=dropped + timedelta(days=grace_days),
            properties=properties,
            namespace_uuid=namespace_uuid,
            released_at=datetime.now(UTC) - timedelta(days=1) if released else None,
        )
        return minted

    def record(self, canonical: str, *, kind: trash.TrashKind = "table") -> dict[str, Any] | None:
        """The trash record of the object dropped under this name, or `None`."""
        held = [row for row in seeding.trashed(self.database_url) if (row["dropped_as"], row["kind"]) == (canonical, kind)]
        assert len(held) <= 1, held
        return held[0] if held else None


def _fingerprint(root: Path) -> dict[str, str]:
    """Every file under `root`, with a hash of its bytes."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def _run(
    estate: _Estate,
    *,
    settings: MaintenanceSettings | None = None,
    report: ReconcileReport | None = None,
    data_roots: set[str] | None = None,
) -> mod.TrashPurgeReport:
    return asyncio.run(
        mod.purge_expired_trash(
            settings or _settings(estate.tmp_path),
            database=estate.database,
            report=report or _clean_report(),
            control=NoopControlEmitter(),
            data_roots=data_roots if data_roots is not None else {estate.data_root},
        )
    )


def test_purge_is_off_by_default(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """An operator has to turn the purge on, since from then on a dropped table is lost once its deadline has passed."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders")
    before = _fingerprint(tmp_path)

    out = _run(estate, settings=_unarmed(tmp_path))

    assert out.enabled is False
    assert out.ran is False
    assert "MAINTENANCE_TRASH_PURGE_ENABLED is off" in (out.reason or "")
    assert out.purged == [] and out.refused == []
    assert _fingerprint(tmp_path) == before, "the disabled purge touched the estate"
    assert Path(location.removeprefix("file://")).is_dir()
    assert estate.record(canonical) is not None


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda r: (r.counts.__setitem__("ghost_projects", 1), setattr(r, "total", 1)), "NOT clean"),
        (lambda r: r.unavailable.append(CategoryUnavailable(category="ghost_projects", reason="openfga down")), "could not check"),
        (lambda r: r.incomplete.append(IncompleteScan(source="fga:tuples", reason="page ceiling")), "INCOMPLETE"),
    ],
    ids=["drift", "unavailable", "incomplete"],
)
def test_a_drifting_report_blocks_the_purge(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, mutate: Callable[[ReconcileReport], object], needle: str
) -> None:
    """A report that could not check something, or not all of it, must not be read as a report without findings."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders")
    report = _clean_report()
    mutate(report)
    before = _fingerprint(tmp_path)

    out = _run(estate, report=report)

    assert out.ran is False
    assert needle in (out.reason or ""), out.reason
    assert _fingerprint(tmp_path) == before
    assert Path(location.removeprefix("file://")).is_dir()
    assert estate.record(canonical) is not None


def test_an_unexpired_record_survives(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """Until the deadline, whoever dropped the table may still undrop it."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", grace_days=7, dropped_at=datetime.now(UTC), released=False)

    out = _run(estate)

    assert out.ran is True
    assert out.due == 0
    assert out.purged == [] and out.refused == []
    assert Path(location.removeprefix("file://")).is_dir()
    assert estate.record(canonical) is not None


def test_a_namespace_record_is_ended_and_deletes_nothing(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """A dropped namespace has a trash record but no files, so the purge needs no credential for the store."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.create_table("team", "orders")  # a live table, so that there is something to delete by mistake
    estate.put_record("archive", uuid=_ARCHIVE_UUID, location="", kind="namespace", properties={UUID_PROPERTY: _ARCHIVE_UUID})
    before = _fingerprint(estate.data)

    out = _run(estate)

    assert [(p.kind, p.id, p.location, p.bytes_deleted) for p in out.purged] == [("namespace", "archive", "", 0)]
    assert _fingerprint(estate.data) == before, "a namespace purge touched the data root"
    assert estate.record("archive", kind="namespace") is None
    assert (doors.routes["credentials"].call_count, doors.routes["end"].call_count) == (0, 1)


def test_an_unreadable_manifest_refuses_every_record(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """The namespace index says which tables are live. If a damaged one were read as empty, live tables would be deleted."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    broken = tmp_path / "broken"
    (broken / "__manifest" / "_versions").mkdir(parents=True)
    (broken / "__manifest" / "_versions" / "1.manifest").write_bytes(b"not a lance manifest")
    orphan = broken / "team$orders"
    orphan.mkdir()
    (orphan / "data.lance").write_bytes(b"payload")
    estate.put_record("team$orders", location=f"file://{orphan}")

    out = _run(estate, data_roots={f"file://{broken}"})

    assert out.ran is True
    assert out.purged == []
    assert "manifest could not be read" in out.refused[0].reason
    assert (orphan / "data.lance").exists()
    assert estate.record("team$orders") is not None


def test_a_location_outside_the_maintained_estate_is_refused(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """A trash record may be wrong or tampered with, and name files that are not the lakehouse's."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    elsewhere = tmp_path / "not-ours" / "team$orders"
    elsewhere.mkdir(parents=True)
    (elsewhere / "data.lance").write_bytes(b"payload")
    estate.put_record("team$orders", location=f"file://{elsewhere}")

    out = _run(estate)

    assert out.purged == []
    assert "outside the maintained estate" in out.refused[0].reason
    assert (elsewhere / "data.lance").exists()
    assert estate.record("team$orders") is not None


def test_a_refusal_whose_reason_is_longer_than_a_note_takes_is_counted_and_reported_in_full(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    location = f"file://{tmp_path / 'not-ours' / ('x' * 2000)}"
    estate.put_record("team$orders", location=location)

    out = _run(estate)

    assert [(one.id, one.attempts, one.reason) for one in out.refused] == [
        ("team$orders", 1, f"location {location!r} is outside the maintained estate (1 roots)")
    ]
    held = estate.record("team$orders")
    assert held is not None
    assert held["refusals"] == 1
    noted = held["refusal"]
    assert TrashRefusalRequest(reason=noted).reason == noted
    assert (noted[:40], noted[-40:]) == (out.refused[0].reason[:40], out.refused[0].reason[-40:])
    assert f" [{len(out.refused[0].reason)} characters, cut here to {len(noted)}] " in noted


@pytest.mark.parametrize("slash", [pytest.param("", id="bare"), pytest.param("/", id="trailing-slash")])
def test_a_store_root_location_is_refused(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, slash: str) -> None:
    """A purge of such a record would delete a whole bucket."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.create_table("team", "orders")
    before = _fingerprint(estate.data)
    estate.put_record("team$orders_bad", location=f"{estate.data_root}{slash}")

    out = _run(estate)

    assert out.purged == []
    assert [r.id for r in out.refused] == ["team$orders_bad"]
    assert "IS a store root" in out.refused[0].reason
    assert _fingerprint(estate.data) == before


def test_a_control_prefix_location_is_refused(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """The namespace index and the staged files of writes lie under these names, and must not be deleted as a table.

    The store decodes a location before it opens it, so `%5Fstaging` is `_staging`. One that decodes to a path with `..`
    names no single place.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.create_table("team", "orders")
    before = _fingerprint(estate.data)
    estate.put_record("evil_manifest", location=f"{estate.data_root}/__manifest")
    estate.put_record("evil_nested", location=f"{estate.data_root}/_staging/some-write.lance")
    estate.put_record("evil_staging", location=f"{estate.data_root}/_staging")
    estate.put_record("evil_encoded", location=f"{estate.data_root}/%5Fstaging/another-write.lance")
    estate.put_record("evil_dotdot", location=f"{estate.data_root}/x/%2e%2e/_staging")

    out = _run(estate)

    assert out.purged == []
    reasons = {r.id: r.reason for r in out.refused}
    assert sorted(reasons) == ["evil_dotdot", "evil_encoded", "evil_manifest", "evil_nested", "evil_staging"]
    assert all("control prefix" in reasons[record] for record in ("evil_encoded", "evil_manifest", "evil_nested", "evil_staging")), reasons
    assert "names no single place" in reasons["evil_dotdot"], reasons["evil_dotdot"]
    assert _fingerprint(estate.data) == before


def test_a_deactivated_warehouses_bucket_is_outside_the_maintained_estate(
    maintenance_database: Database, tmp_path: Path, catalog_database: PostgresDatabase
) -> None:
    """Nobody may touch the data of a deactivated warehouse, so the purge must not delete there either."""

    seeding.put_warehouse(catalog_database.url, {"id": "wh-live", "bucket": "bkt-live", "project": "acme"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-gone", "bucket": "bkt-quarantined", "project": "acme", "status": "deactivated"})
    settings = _settings(tmp_path)

    roots = mod.maintained_roots(settings, maintenance_database)

    assert "s3://bkt-live" in roots
    assert "s3://bkt-quarantined" not in roots, "a quarantined tenant's bucket entered the reclaimable estate"

    # The purge runs on a local root that it can read. An S3 root would be refused because its manifest is unreadable.
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.put_record("q$table", location="s3://bkt-quarantined/uuid_q$table")
    out = _run(estate, data_roots={estate.data_root})
    assert out.purged == []
    assert "outside the maintained estate" in out.refused[0].reason


def _purges(estate: _Estate) -> tuple[bool, str | None]:
    out = asyncio.run(mod.purge_expired_trash(_settings(estate.tmp_path), database=estate.database, report=_clean_report(), control=NoopControlEmitter()))
    return out.ran, out.reason


def _releases(estate: _Estate) -> tuple[bool, str | None]:
    out = asyncio.run(trash_release.release_expired_trash(_settings(estate.tmp_path), database=estate.database))
    return out.ran, out.reason


def test_one_records_failed_release_is_reported_as_failed_and_the_step_goes_on(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """The first release fails with an error that nobody expects. The records are namespaces, which have no files, so that
    nothing but the catalog's release door decides about them."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    for name, days in (("team", 60), ("archive", 50)):
        estate.put_record(name, location="", kind="namespace", released=False, dropped_at=_NOW - timedelta(days=days))
    answer = cast(Callable[..., httpx.Response], doors.routes["release"].side_effect)
    failures = iter([RuntimeError("the transport failed in a way the client does not wrap")])

    def _fails_once(request: httpx.Request, **matched: str) -> httpx.Response:
        if (failure := next(failures, None)) is not None:
            raise failure
        return answer(request, **matched)

    doors.routes["release"].side_effect = _fails_once

    out = asyncio.run(trash_release.release_expired_trash(_settings(tmp_path, s3_bucket=""), database=estate.database))

    # Their random uuids decide which of the two comes first, so either may be the one that failed.
    assert ([one.error for one in out.failed], {one.id for one in (*out.failed, *out.released)}, len(out.released), out.refused) == (
        ["RuntimeError: the transport failed in a way the client does not wrap"],
        {"team", "archive"},
        1,
        [],
    ), out


def test_the_backstop_releases_at_most_its_cap_and_says_how_many_it_left(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    for name in ("a", "b", "c"):
        estate.put_record(name, location="", kind="namespace", released=False, dropped_at=_NOW - timedelta(days=60))
    settings = _settings(tmp_path, s3_bucket="", trash_release_max_per_tick=2)

    out = asyncio.run(trash_release.release_expired_trash(settings, database=estate.database))

    assert (len(out.released), out.capped, doors.routes["release"].call_count) == (2, 1, 2), out


def test_a_record_the_catalog_refuses_run_after_run_frees_its_slot_to_the_one_behind_it(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """The run has room for one record. The catalog counts each refusal on the record, and a refused one goes last."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    stuck = estate.put_record("stuck", location="", kind="namespace", released=False, dropped_at=_NOW - timedelta(days=60))
    estate.put_record("behind", location="", kind="namespace", released=False, dropped_at=_NOW - timedelta(days=50))
    answer = cast(Callable[..., httpx.Response], doors.routes["release"].side_effect)
    note = cast(Callable[..., httpx.Response], doors.routes["refusals"].side_effect)
    why = "a live namespace holds the record's name again"

    def _refusing_the_stuck_one(request: httpx.Request, kind: str, uuid: str) -> httpx.Response:
        if uuid != stuck:
            return answer(request, kind=kind, uuid=uuid)
        note(httpx.Request("POST", f"{CATALOG_URL}/refusals", json={"reason": why}), kind=kind, uuid=uuid)
        return httpx.Response(409, json={"code": 19, "detail": why})

    doors.routes["release"].side_effect = _refusing_the_stuck_one
    settings = _settings(tmp_path, s3_bucket="", trash_release_max_per_tick=1)

    runs = [asyncio.run(trash_release.release_expired_trash(settings, database=estate.database)) for _ in range(2)]

    assert [([one.id for one in run.refused], [one.id for one in run.released], run.capped) for run in runs] == [(["stuck"], [], 1), ([], ["behind"], 1)]


def test_a_record_the_backstop_holds_itself_takes_no_request_of_the_cap(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.put_record("elsewhere", location="s3://no-bucket-this-tick-read/t", released=False, dropped_at=_NOW - timedelta(days=60))
    estate.put_record("behind", location="", kind="namespace", released=False, dropped_at=_NOW - timedelta(days=50))
    settings = _settings(tmp_path, s3_bucket="", trash_release_max_per_tick=1)

    out = asyncio.run(trash_release.release_expired_trash(settings, database=estate.database))

    assert ([one.id for one in out.refused], [one.id for one in out.released], out.capped) == (["elsewhere"], ["behind"], 0), out


@pytest.mark.parametrize(
    ("act", "released", "stopped_by"),
    [
        pytest.param(_purges, True, "the maintained estate or the trash listing could not be read (InternalError: ", id="the-purge"),
        pytest.param(_releases, False, "the trash, the warehouse registry or the estate could not be read (InternalError: ", id="the-release"),
    ],
)
def test_a_reclaimer_that_cannot_read_the_warehouses_does_not_run(  # noqa: PLR0913 — the fixtures and the case
    tmp_path: Path,
    doors: respx.MockRouter,
    catalog_database: PostgresDatabase,
    maintenance_database: Database,
    act: Callable[[_Estate], tuple[bool, str | None]],
    released: bool,
    stopped_by: str,
) -> None:
    """The warehouses say which buckets hold tables. If one were left out, every live table in its bucket would look gone.

    The read fails because maintenance's grant on the warehouses table is revoked.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    seeding.put_warehouse(catalog_database.url, {"id": "wh-live", "bucket": "bkt-live", "project": "acme"})
    estate.drop_recoverably("team", "orders", released=released)
    with psycopg.connect(catalog_database.url, autocommit=True) as owner:
        owner.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sql.Identifier(SCHEMA, "warehouses"), sql.Identifier(ROLES.maintenance)))
    before = _fingerprint(estate.data)

    ran, reason = act(estate)

    asked = [route.name for route in doors.routes if route.called]
    assert (ran, asked, _fingerprint(estate.data)) == (False, [], before)
    assert (reason or "").startswith(stopped_by), reason


def test_a_record_the_catalog_does_not_end_keeps_its_record(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """The files are gone, but only the trash record says what else the table left behind, so the next run needs it."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, _ = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID)
    doors.routes["end"].mock(return_value=httpx.Response(503, json={"code": 17, "detail": "the store did not answer"}))

    out = _run(estate)

    assert (out.purged, [(r.kind, r.id) for r in out.refused]) == ([], [("table", canonical)])
    assert "could not decide" in out.refused[0].reason
    assert estate.record(canonical) is not None


def test_the_record_is_ended_only_once_its_bytes_are_gone(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """Without its record, nobody would know of files that are still there. The catalog's door looks for them when asked."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    _, location = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID)
    path = Path(location.removeprefix("file://"))
    bytes_at_the_end: list[bool] = []
    ended = end_door(estate.database_url)

    def _probing(request: httpx.Request, kind: str, uuid: str) -> httpx.Response:
        bytes_at_the_end.append(path.exists())
        return ended(request, kind, uuid)

    doors.routes["end"].mock(side_effect=_probing)

    out = _run(estate)

    assert ([p.id for p in out.purged], bytes_at_the_end) == (["team$orders"], [False]), "the record was ended while its bytes were still there"


def test_an_expired_record_the_catalog_has_not_released_is_not_purged(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """Before it releases a record, the catalog lets an undrop started at the deadline finish, and tells everybody who
    loses access."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    _, location = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID, released=False)

    out = _run(estate)

    asked = [route.name for route in doors.routes if route.called]
    assert (out.purged, out.refused, Path(location.removeprefix("file://")).exists(), asked) == ([], [], True, [])


def test_the_purge_is_capped_per_tick_oldest_first(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """The run reports how many records it left, and the next run takes them."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    oldest, oldest_path = estate.drop_recoverably("team", "a", dropped_at=_NOW - timedelta(days=90))
    middle, middle_path = estate.drop_recoverably("team", "b", dropped_at=_NOW - timedelta(days=60))
    newest, newest_path = estate.drop_recoverably("team", "c", dropped_at=_NOW - timedelta(days=30))

    out = _run(estate, settings=_settings(tmp_path, trash_purge_max_per_tick=2))

    assert out.due == 3
    assert out.capped == 1
    assert [p.id for p in out.purged] == [oldest, middle]
    assert not Path(oldest_path.removeprefix("file://")).exists()
    assert not Path(middle_path.removeprefix("file://")).exists()
    assert Path(newest_path.removeprefix("file://")).is_dir(), "the capped record was purged anyway"
    assert estate.record(newest) is not None

    again = _run(estate, settings=_settings(tmp_path, trash_purge_max_per_tick=2))
    assert [p.id for p in again.purged] == [newest]
    assert again.capped == 0


def test_a_record_refused_before_gives_its_purge_slot_to_one_never_refused(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """Each run has room for one record. One that is refused every time must not keep the others waiting for ever."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    stuck = estate.put_record("team$stuck", location=f"file://{tmp_path / 'not-ours'}", dropped_at=_NOW - timedelta(days=90))
    seeding.put_trash(estate.database_url, stuck, name="team$stuck", refusals=57)
    older, _ = estate.drop_recoverably("team", "older", dropped_at=_NOW - timedelta(days=60))
    newer, _ = estate.drop_recoverably("team", "newer", dropped_at=_NOW - timedelta(days=30))
    settings = _settings(tmp_path, trash_purge_max_per_tick=1)

    runs = [_run(estate, settings=settings) for _ in range(3)]

    assert [([one.id for one in run.purged], [one.id for one in run.refused], run.capped) for run in runs] == [
        ([older], [], 2),
        ([newer], [], 1),
        ([], ["team$stuck"], 0),
    ]


def test_one_control_event_per_purged_record(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """Each goes to the catalog with the request that ends the record.

    An event says `table_purged`, since `table_dropped` would read as if somebody had just dropped the table. The uuids
    come from the trash record. The namespace of one table is dropped here, so it could not be asked for its own.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    dropped = _NOW - timedelta(days=30)
    canonical, _ = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID, namespace_uuid=_TEAM_UUID, dropped_at=dropped)
    orphaned, _ = estate.drop_recoverably("gone", "t", uuid=_T_UUID, namespace_uuid=_GONE_UUID, dropped_at=dropped)
    estate.ns.drop_namespace(DropNamespaceRequest(id=["gone"]))
    estate.put_record("archive", uuid=_ARCHIVE_UUID, location="", kind="namespace", properties={UUID_PROPERTY: _ARCHIVE_UUID}, dropped_at=dropped)

    out = _run(estate)

    sent = [TrashEndRequest.model_validate_json(call.request.content).event for call in doors.routes["end"].calls]
    events = [CatalogControlEvent.model_validate(event) for event in sent]
    assert (len(out.purged), len(events)) == (3, 3)
    assert {(e.action, e.object_type, e.object_id, e.object_name, e.object_uuid, e.namespace_uuid) for e in events} == {
        ("table_purged", "table", f"table:{_ORDERS_UUID}", canonical, _ORDERS_UUID, _TEAM_UUID),
        ("table_purged", "table", f"table:{_T_UUID}", orphaned, _T_UUID, _GONE_UUID),
        ("namespace_purged", "namespace", f"namespace:{_ARCHIVE_UUID}", "archive", _ARCHIVE_UUID, None),
    }
    assert all(e.actor == "service:maintenance" for e in events)
    expired = (dropped + timedelta(days=7)).isoformat()
    assert {e.object_name: e.extra for e in events} == {p.id: {"expires_at": expired, "bytes_deleted": p.bytes_deleted} for p in out.purged}
    # An event stays small: it points to an object and carries none of its data.
    assert all(len(json.dumps(e.extra)) < 512 for e in events)


def test_a_second_refusal_counts_up_rather_than_looking_like_the_first(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """An operator must be able to see that a record is stuck, and has not just been refused for the first time."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    estate.reregister("team", "orders", location=location)
    settings = _settings(tmp_path, trash_purge_enabled=True)

    _run(estate, settings=settings)
    out = _run(estate, settings=settings)

    record = estate.record(canonical)
    assert record is not None
    assert record["refusals"] == 2, f"the second refusal did not count up: {record}"
    assert [(r.uuid, r.attempts) for r in out.refused] == [(str(record["object_uuid"]), 2)], (
        "the report does not carry the record's uuid and its accumulated count"
    )


def _a_refusal_the_catalog_cannot_note(estate: _Estate, doors: respx.MockRouter, _monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    """A table that is registered again, so its purge is refused, and the catalog fails to note the refusal."""
    doors.routes["refusals"].mock(return_value=httpx.Response(503, json={"code": 17, "detail": "the control root is unreachable"}))
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    estate.reregister("team", "orders", location=location)
    return canonical, None


def _a_row_read_the_database_does_not_answer(estate: _Estate, _doors: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    """Two dropped tables. The database does not answer the read of the first one's data directories."""
    broken, location = estate.drop_recoverably("team", "a", dropped_at=_NOW - timedelta(days=60))
    ordinary, _ = estate.drop_recoverably("team", "b", dropped_at=_NOW - timedelta(days=30))
    read = mod.directories_to_end

    def _unanswered_for_the_first(database: Database, at: str, *, uuid: str) -> list[base_registry.RecordedBase]:
        if at == location:
            raise ServiceUnavailableError("the catalog's database did not answer")
        return read(database, at, uuid=uuid)

    monkeypatch.setattr(mod, "directories_to_end", _unanswered_for_the_first)
    return broken, ordinary


def _bytes_the_store_refuses_to_delete(estate: _Estate, _doors: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    """Two dropped tables. The store refuses to delete the first one's objects."""
    kept, location = estate.drop_recoverably("team", "a", dropped_at=_NOW - timedelta(days=60))
    ordinary, _ = estate.drop_recoverably("team", "b", dropped_at=_NOW - timedelta(days=30))
    delete = mod.delete_objects

    def _refused_for_the_first(at: str, storage_options: StorageOptions, paths: list[str]) -> None:
        if at == location:
            raise StoreRefusedError("the store refused to delete 1 object")
        delete(at, storage_options, paths)

    monkeypatch.setattr(mod, "delete_objects", _refused_for_the_first)
    return kept, ordinary


@pytest.mark.parametrize(
    ("arrange", "cause"),
    [
        pytest.param(_a_refusal_the_catalog_cannot_note, "still registered", id="a-refusal-the-catalog-cannot-note"),
        pytest.param(_a_row_read_the_database_does_not_answer, "ServiceUnavailableError", id="a-records-row-read-is-not-answered"),
        pytest.param(_bytes_the_store_refuses_to_delete, "StoreRefusedError", id="its-bytes-are-refused-deletion"),
    ],
)
def test_one_records_failure_is_its_refusal_and_the_run_goes_on(
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
    tmp_path: Path,
    doors: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    arrange: Callable[[_Estate, respx.MockRouter, pytest.MonkeyPatch], tuple[str, str | None]],
    cause: str,
) -> None:
    """One record that fails, in whatever way, must not stop the run. The run still purges the next one, and its log line and
    its counters are still written."""
    from maintenance.core import metrics as metrics_mod

    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    refused, purged = arrange(estate, doors, monkeypatch)
    counted: list[tuple[int, dict[str, object]]] = []
    monkeypatch.setattr(metrics_mod._trash_refused, "add", lambda value, attributes=None, **_: counted.append((value, dict(attributes or {}))))
    caplog.set_level("INFO", logger=mod.__name__)

    out = _run(estate)

    lines = [vars(line) for line in caplog.records if line.getMessage() == "trash_purge"]
    assert ([r.id for r in out.refused], [p.id for p in out.purged]) == ([refused], [purged] if purged else [])
    assert cause in out.refused[0].reason, out.refused[0].reason
    refused_counted = {str(attributes["lance.maintenance.kind"]): value for value, attributes in counted}
    assert ([(line["refused"], line["purged"]) for line in lines], refused_counted) == ([(1, 1 if purged else 0)], {"table": 1, "namespace": 0})


@pytest.mark.parametrize("enabled", [pytest.param(False, id="beside-a-purge-that-is-off"), pytest.param(True, id="over-an-enabled-purge")])
def test_a_dry_run_names_what_it_would_purge_and_deletes_nothing(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, enabled: bool
) -> None:
    """An operator can see what the purge would delete before turning it on. With both settings on, nothing is deleted."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    before = _fingerprint(tmp_path)

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=enabled, trash_purge_dry_run=True))

    assert out.ran is True, f"the dry run never got past the gates: {out.reason}"
    assert out.dry_run is True
    assert out.due == 1
    assert [r.id for r in out.would_purge] == [canonical], f"the plan does not name the record: {out.would_purge}"
    assert out.purged == [], "a DRY run reported an actual purge"
    assert _fingerprint(tmp_path) == before, "the dry run mutated the estate"
    assert Path(location.removeprefix("file://")).is_dir(), "the dry run deleted the bytes"
    assert estate.record(canonical) is not None, "the dry run cleared the trash record"


def test_a_dry_run_does_not_write_the_refusal_memory_either(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """A real purge counts each refusal on the record. A dry run reports the refusal but must not count it."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    estate.reregister("team", "orders", location=location)  # registered again, so its purge is refused

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False, trash_purge_dry_run=True))

    assert [r.id for r in out.refused] == [canonical], "the dry run hid the refusal it was meant to preview"
    record = estate.record(canonical)
    assert record is not None
    assert record["refusals"] == 0, f"the dry run wrote the refusal memory: {record}"


def test_the_dry_run_reports_the_same_gate_that_would_block_a_real_purge(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """The drift report has a finding, so a real purge would not run. An empty plan without that reason would read as if there
    were nothing to purge."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    drifting = _clean_report()
    drifting.counts["ghost_projects"] = 1
    drifting.total = 1

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False, trash_purge_dry_run=True), report=drifting)

    assert out.ran is False
    assert "NOT clean" in (out.reason or ""), out.reason
    assert out.would_purge == []


def test_a_dry_run_tick_is_distinguishable_on_the_reclamation_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator who turns the purge on and leaves the dry run on deletes nothing. The counters must show that."""
    from maintenance.core import metrics as metrics_mod

    exported = Exported()
    names = {"_trash_purged": "purged", "_trash_refused": "purge_refused", "_trash_bytes": "bytes_reclaimed", "_trash_planned": "purge_planned"}
    for held, name in names.items():
        monkeypatch.setattr(metrics_mod, held, exported.meter.create_counter(f"maintenance.trash.{name}"))

    metrics_mod.record_trash_purge(purged_by_kind={}, refused_by_kind={"table": 2}, bytes_reclaimed=0, planned_by_kind={"table": 3}, dry_run=True)

    preview = {"lance.maintenance.dry_run": "true"}
    by_kind = [({**preview, "lance.maintenance.kind": kind}, count) for kind, count in (("namespace", 0), ("table", 0))]
    assert {name: exported.points(f"maintenance.trash.{name}") for name in names.values()} == {
        "purged": by_kind,
        "purge_refused": [({**preview, "lance.maintenance.kind": "namespace"}, 0), ({**preview, "lance.maintenance.kind": "table"}, 2)],
        "bytes_reclaimed": [(preview, 0)],
        "purge_planned": [({**preview, "lance.maintenance.kind": "namespace"}, 0), ({**preview, "lance.maintenance.kind": "table"}, 3)],
    }


def test_the_purge_blocker_names_only_the_categories_that_actually_block() -> None:
    """Some categories do not block the purge. If the reason named one, an operator would work on it in vain."""
    report = _clean_report()
    report.counts.update({"ghost_projects": 1, "orphan_buckets": 12, "unreachable_namespaces": 4})
    report.total = 13  # as `reconcile` counts it: only the categories that block

    reason = mod.report_is_clean(report)

    assert reason is not None
    assert "ghost_projects" in reason and "orphan_buckets" in reason, reason
    assert "unreachable_namespaces" not in reason, f"the blocker names a non-gating category: {reason}"


def test_a_table_recovered_after_the_liveness_snapshot_is_still_refused(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge reads which tables are live once, before it goes through the records. A table undropped after that read must
    not lose its files. The test undrops it from inside the read, so the order is certain."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders")

    real_liveness = mod.liveness_across
    reads: list[None] = []

    def _snapshot_then_undrop(*args: Any, **kwargs: Any) -> Any:
        result = real_liveness(*args, **kwargs)
        if not reads:
            estate.reregister("team", "orders", location=location)
        reads.append(None)
        return result

    monkeypatch.setattr(mod, "liveness_across", _snapshot_then_undrop)

    out = _run(estate)

    # If the undrop had failed, a purge would be right.
    live_now = mod.manifest_liveness(estate.data_root, StorageOptions())
    assert live_now is not None and canonical in live_now.ids, f"the mid-tick undrop did not land; this test proves nothing: {live_now}"

    assert out.purged == [], f"purge reclaimed a table that was re-registered during the tick: {out.purged}"
    assert [(r.kind, r.id) for r in out.refused] == [("table", canonical)], out.refused
    assert "still registered" in out.refused[0].reason, out.refused[0].reason
