"""The expired-trash purge (#79) — reclamation, against REAL stores.

This is the first thing in ``services/maintenance`` that deletes bytes it did not write, so the harness
is deliberately the same shape as ``test_a_recoverable_drop_and_its_undrop.py`` / ``test_reconcile_report.py``: a real
``file://`` control root written with the real ``lakehouse.records.trash`` primitives, and a real
Lance estate built through ``lance_namespace.connect("dir", …)`` — the impl the chart runs. Nothing about
the object store or the trash registry is mocked, because every interesting refusal in this module is a
statement about what is REALLY on disk, and a double would happily agree with a wrong one.

The recoverable drop is reproduced faithfully rather than simulated: a table is created through the
backend and then ``deregister_table``-d, which is exactly what the catalog does when a grace period is
configured — the manifest row goes away, the bytes stay. A trash record over those bytes is therefore the
real thing, not a fixture shaped like one.

The catalog's trash doors are the one seam that is faked ([[XC-084]]), by ``trash_doors``, which acts with the same
``lakehouse.records.trash`` calls the doors make: the purge deletes a table's bytes under the session the catalog vends and then
asks the catalog to end the record, which revokes the grants it still holds. What the catalog judges before it acts is
its own tests' claim; these hold what the purge does around it, the load-bearing ordering rule included: the record is
ended only once its bytes are gone.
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
from tests.control_emitter_double import ControlEmitterDouble
from tests.exported_points import Exported
from tests.integration.maintenance_vend_doors import CATALOG_URL, end_door, trash_doors
from tests.postgres_server import ROLES, PostgresDatabase

from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import SCHEMA, Database
from lakehouse.maintenance_doors import TrashRefusalRequest
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import base_registry, trash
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


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #


def _settings(tmp_path: Path, **over: Any) -> MaintenanceSettings:
    """Maintenance settings pointed at a local control root, with the purge ARMED unless told otherwise."""
    base: dict[str, Any] = {
        "s3_bucket": "lance-catalog",
        "s3_secret_access_key": SecretStr("unit"),
        "control_root": f"file://{tmp_path / 'control'}",
        "trash_purge_enabled": True,
        "catalog_url": CATALOG_URL,
    }
    return MaintenanceSettings(**{**base, **over})


@pytest.fixture(autouse=True)
def doors(catalog_database: PostgresDatabase) -> Iterator[respx.MockRouter]:
    """The catalog's trash doors over this test's database, vending a session for every trashed object and ending one
    as the catalog ends it ([[XC-084]]): which objects it acts on is the catalog's own tests' claim."""
    with trash_doors(catalog_database.url) as router:
        yield router


def _clean_report() -> ReconcileReport:
    """A drift report that certifies the estate: every category checked and empty."""
    return ReconcileReport(checked_at=_NOW.isoformat(), counts=dict.fromkeys(CATEGORIES, 0), total=0)


class _Estate:
    """A real ``dir``-backend Lance estate plus a real trash registry on a local control root, and maintenance's pool on
    the catalog's database, which holds the warehouses."""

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
        """Create a REAL table through the backend and return its recorded location."""
        if len(segments) > 1:
            with_parent = list(segments[:-1])
            for depth in range(1, len(with_parent) + 1):
                # already-exists is fine; the estate only needs the parent to be there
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
        """The catalog's recoverable drop, for real: deregister (bytes stay) + file a trash record.

        Returns ``(canonical_id, location)``. ``dropped_at`` in the past is how a record becomes EXPIRED. ``uuid`` is the
        table's, which the record is filed under and its row keeps, as the catalog's drop keeps both (ADR 0173
        §6, §8); a fresh one when none is named, and an empty one files a record that keeps no uuid to read.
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
        """The undrop's re-register, for real: the dropped table's own bytes back under its name, at its location."""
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
        """Hold an object as dropped, its row stamped released as the catalog's release door leaves one unless
        ``released`` is false, and answer its uuid. Dropped thirty days ago unless ``dropped_at`` says when."""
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
        """The row of the one object dropped under ``canonical``, or ``None``: each test drops a name once."""
        held = [row for row in seeding.trashed(self.database_url) if (row["dropped_as"], row["kind"]) == (canonical, kind)]
        assert len(held) <= 1, held
        return held[0] if held else None


def _fingerprint(root: Path) -> dict[str, str]:
    """Every file under ``root`` by relative path → a hash of its bytes."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def _run(
    estate: _Estate,
    *,
    settings: MaintenanceSettings | None = None,
    report: ReconcileReport | None = None,
    control: ControlEmitterDouble | None = None,
    data_roots: set[str] | None = None,
) -> mod.TrashPurgeReport:
    return asyncio.run(
        mod.purge_expired_trash(
            settings or _settings(estate.tmp_path),
            database=estate.database,
            report=report or _clean_report(),
            control=cast(Any, control) if control is not None else None,
            control_root=estate.control_root,
            data_roots=data_roots if data_roots is not None else {estate.data_root},
        )
    )


# --------------------------------------------------------------------------- #
# the default: report-only, still
# --------------------------------------------------------------------------- #


def test_purge_is_off_by_default(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """The shipped configuration reclaims NOTHING.

    Reclamation is opt-in for the same reason the grace period is: turning it on changes what a drop
    means for every caller (past the deadline, unrecoverable). The estate must come out byte-identical
    and the record must survive, so "off" is proven behaviourally rather than by reading the flag back.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders")
    before = _fingerprint(tmp_path)

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False))

    assert out.enabled is False
    assert out.ran is False
    assert "MAINTENANCE_TRASH_PURGE_ENABLED is off" in (out.reason or "")
    assert out.purged == [] and out.refused == []
    assert _fingerprint(tmp_path) == before, "the disabled purge touched the estate"
    assert Path(location.removeprefix("file://")).is_dir()
    assert estate.record(canonical) is not None


# --------------------------------------------------------------------------- #
# the gate: the drift report is what earns the delete permission
# --------------------------------------------------------------------------- #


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
    """Three ways a report fails to certify the estate, and all three stop reclamation.

    Findings block for the obvious reason. UNAVAILABLE and INCOMPLETE block for the less obvious one:
    those are questions the report tried to answer and could not, and a reclaimer acting on a scan that
    half-failed is precisely the failure the report-first rule exists to prevent. A permanently-broken
    FGA connection must never read as "no drift, go ahead and delete".
    """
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


# --------------------------------------------------------------------------- #
# the happy path
# --------------------------------------------------------------------------- #


def test_an_unexpired_record_survives(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """Inside the grace window nothing happens — the deadline is the whole contract with the dropper."""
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
    """#96: a recoverable CASCADE trashes namespaces too, and a namespace owns no bytes.

    Its record carries ``location=""`` — a manifest ROW is all there ever was — so the purge asks no session, touches
    the data root not at all, and has the catalog end the record under its own kind: a record ended under the wrong kind
    hashes the wrong key, silently no-ops, and re-purges every tick forever.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.create_table("team", "orders")  # a live sibling, so "nothing deleted" is a real claim
    estate.put_record("archive", uuid=_ARCHIVE_UUID, location="", kind="namespace", properties={UUID_PROPERTY: _ARCHIVE_UUID})
    before = _fingerprint(estate.data)

    out = _run(estate)

    assert [(p.kind, p.id, p.location, p.bytes_deleted) for p in out.purged] == [("namespace", "archive", "", 0)]
    assert _fingerprint(estate.data) == before, "a namespace purge touched the data root"
    assert estate.record("archive", kind="namespace") is None
    assert (doors.routes["credentials"].call_count, doors.routes["end"].call_count) == (0, 1)


# --------------------------------------------------------------------------- #
# the refusal ladder
# --------------------------------------------------------------------------- #


def test_an_unreadable_manifest_refuses_every_record(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """A manifest we cannot READ is not a manifest that says "nothing is live".

    Collapsing those two is how a broken index authorises deleting the whole estate. The probe that lets
    a FRESH root answer ``set()`` must not also swallow a corrupt one, so this points the purge at a root
    whose ``__manifest`` has a ``_versions`` directory full of garbage: present, unreadable, refuse all.
    """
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
    """A record's ``location`` is DATA, not a promise. Nothing constrains what the catalog wrote there.

    A location under a bucket this service does not maintain (another deployment's, a typo, a tampered
    record) is refused rather than deleted — the maintained estate is the boundary of what a reclaimer
    may touch at all.
    """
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
    """``location = "s3://bkt"`` would ``delete_dir`` a whole bucket, in either spelling. One malformed record, one estate."""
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
    """The estate's OWN state lives under those prefixes — the registries, the claims, the manifest.

    Checked on EVERY path segment, not just the last: ``…/_file_identities/x.json`` names a file inside the commit
    records, and a final-segment-only rule would cheerfully delete it.

    Judged at the place the purge deletes, the location as it decodes ([[LH-319]]): ``%5Ffile_identities`` opens
    ``_file_identities``,
    and a spelling that names no single place once decoded (``x/%2e%2e``) is refused before any path rule.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.create_table("team", "orders")
    before = _fingerprint(estate.data)
    estate.put_record("evil_manifest", location=f"{estate.data_root}/__manifest")
    estate.put_record("evil_nested", location=f"{estate.data_root}/_file_identities/some-record.json")
    # [[LH-279]] The catalog's base records: purging one would un-sanction a recorded clone source.
    estate.put_record("evil_bases", location=f"{estate.data_root}/_bases")
    estate.put_record("evil_encoded", location=f"{estate.data_root}/%5Ffile_identities/another-record.json")
    estate.put_record("evil_dotdot", location=f"{estate.data_root}/x/%2e%2e/_file_identities")

    out = _run(estate)

    assert out.purged == []
    reasons = {r.id: r.reason for r in out.refused}
    assert sorted(reasons) == ["evil_bases", "evil_dotdot", "evil_encoded", "evil_manifest", "evil_nested"]
    assert all("control prefix" in reasons[record] for record in ("evil_bases", "evil_encoded", "evil_manifest", "evil_nested")), reasons
    assert "names no single place" in reasons["evil_dotdot"], reasons["evil_dotdot"]
    assert _fingerprint(estate.data) == before


def test_a_deactivated_warehouses_bucket_is_outside_the_maintained_estate(
    maintenance_database: Database, tmp_path: Path, catalog_database: PostgresDatabase
) -> None:
    """Deactivate is offboarding step one: the resolver already 403s every operation on that tenant.

    Reclaiming its dropped tables would be the one process still destroying data the estate has said
    nobody may touch — and unlike the orphan REPORT (which deliberately still scans a quarantined
    warehouse, because naming findings changes nothing on disk), this one deletes.
    """

    seeding.put_warehouse(catalog_database.url, {"id": "wh-live", "bucket": "bkt-live", "project": "acme"})
    seeding.put_warehouse(catalog_database.url, {"id": "wh-gone", "bucket": "bkt-quarantined", "project": "acme", "status": "deactivated"})
    settings = _settings(tmp_path)

    roots = mod.maintained_roots(settings, maintenance_database)

    assert "s3://bkt-live" in roots
    assert "s3://bkt-quarantined" not in roots, "a quarantined tenant's bucket entered the reclaimable estate"

    # ...and a record pointing into it is refused end-to-end, not merely absent from a set. Driven over
    # a readable local root, because an s3:// root this process cannot reach would refuse for the
    # OTHER reason (unreadable manifest) and prove nothing about the quarantine rule.
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.put_record("q$table", location="s3://bkt-quarantined/uuid_q$table")
    out = _run(estate, data_roots={estate.data_root})
    assert out.purged == []
    assert "outside the maintained estate" in out.refused[0].reason


def _purges(estate: _Estate) -> tuple[bool, str | None]:
    out = asyncio.run(mod.purge_expired_trash(_settings(estate.tmp_path), database=estate.database, report=_clean_report(), control_root=estate.control_root))
    return out.ran, out.reason


def _releases(estate: _Estate) -> tuple[bool, str | None]:
    out = asyncio.run(trash_release.release_expired_trash(_settings(estate.tmp_path), database=estate.database))
    return out.ran, out.reason


def test_one_records_failed_release_is_reported_as_failed_and_the_step_goes_on(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """The release promises "never raises" as the purge does, by construction: a record whose release fails in a way the
    catalog's client answers for nothing is reported failed with its cause, and the record after it is released ([[LH-572]]).
    Namespace records under no root, so each reaches the release door with nothing else deciding it first."""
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

    # Which of the two is asked first follows the uuids they are filed under.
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
    """The catalog counts each refusal it judges on the record, as its release door does (its refusals door)."""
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
    """The purge's maintained estate and the release's roots are built from every warehouse, and a warehouse either
    cannot read may hold the bucket a live table's location is under: a root left out reads every live table under it
    as gone. So a database refusing the read stops the step with its reason, before a record is judged, rather than
    leaving that warehouse out of the map. Staged as an operator would: maintenance's grant on the warehouses revoked."""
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


# --------------------------------------------------------------------------- #
# ordering: the record is ended only once its bytes are gone
# --------------------------------------------------------------------------- #


def test_a_record_the_catalog_does_not_end_keeps_its_record(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, doors: respx.MockRouter
) -> None:
    """An end the catalog does not make leaves the record, and the purge reports why rather than claiming a purge.

    The record is all that names what the object kept (its records, its claim, its base record), so it must survive for
    the next tick to end, whatever happened to the bytes before.
    """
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
    """The ordering stated positively, so a swap fails even on the SUCCESS path: the end door probes the recorded path
    at the moment it is asked, and delete-then-end means it finds nothing there."""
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
    """The catalog vends a record's bytes session and ends it only once the release has run ([[XC-084]]): the settle an
    undrop admitted at the deadline needs, and the telling of each person who loses access, come first. So the purge
    leaves an expired record the catalog has not released for the tick that releases it, and asks no door of it."""
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    _, location = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID, released=False)

    out = _run(estate)

    asked = [route.name for route in doors.routes if route.called]
    assert (out.purged, out.refused, Path(location.removeprefix("file://")).exists(), asked) == ([], [], True, [])


# --------------------------------------------------------------------------- #
# the per-tick cap
# --------------------------------------------------------------------------- #


def test_the_purge_is_capped_per_tick_oldest_first(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """A backlog is drained over ticks, not turned into one unbounded delete storm.

    The remainder is REPORTED (``capped``), never silently dropped — a cap that reads as "that was all of
    them" is the same class of lie as a truncated scan reporting an estate clean. Oldest-first, so a
    capped run is reproducible rather than a lottery.
    """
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

    # ...and the next tick takes it, which is what makes the cap a pacing device rather than a ceiling.
    again = _run(estate, settings=_settings(tmp_path, trash_purge_max_per_tick=2))
    assert [p.id for p in again.purged] == [newest]
    assert again.capped == 0


def test_a_record_refused_before_gives_its_purge_slot_to_one_never_refused(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """The cap cuts the due list before any record is judged, so the list is ordered by refusals first and the deadline
    second: a record no purge can take does not hold the slot of one behind it on every tick. Measured on the deployed
    estate 2026-09-20: 884 expired records, a cap of 25, 18 of them refused as outside the maintained estate."""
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


# --------------------------------------------------------------------------- #
# the announcement
# --------------------------------------------------------------------------- #


def test_one_control_event_per_purged_record(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """A reclamation is a governance change, so it lands on the control stream — one event per record.

    The verbs are the PURGE's own, `table_purged` / `namespace_purged`, not the drop actions: under `table_dropped` an
    automated reclamation would read as a person deleting the table, a deletion with a service identity in the actor
    column. "Someone decided to remove this" and "the grace period ran out" differ in cause, in appealability and in
    finality, so they get two names, and the action alone says which.

    ``extra`` is a pointer payload (claim-check): the deadline and the size, and nothing the action already says.

    Each event names its object's uuid and its namespace's (ADR 0173 §10), both as the trash record keeps them from the
    drop: a namespace dropped since names no live row to read its uuid from.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    dropped = _NOW - timedelta(days=30)
    canonical, _ = estate.drop_recoverably("team", "orders", uuid=_ORDERS_UUID, namespace_uuid=_TEAM_UUID, dropped_at=dropped)
    orphaned, _ = estate.drop_recoverably("gone", "t", uuid=_T_UUID, namespace_uuid=_GONE_UUID, dropped_at=dropped)
    estate.ns.drop_namespace(DropNamespaceRequest(id=["gone"]))
    estate.put_record("archive", uuid=_ARCHIVE_UUID, location="", kind="namespace", properties={UUID_PROPERTY: _ARCHIVE_UUID}, dropped_at=dropped)
    control = ControlEmitterDouble()

    out = _run(estate, control=control)

    assert len(out.purged) == 3
    assert {(e.action, e.object_type, e.object_id, e.object_name, e.object_uuid, e.namespace_uuid) for e in control.events} == {
        ("table_purged", "table", f"table:{_ORDERS_UUID}", canonical, _ORDERS_UUID, _TEAM_UUID),
        ("table_purged", "table", f"table:{_T_UUID}", orphaned, _T_UUID, _GONE_UUID),
        ("namespace_purged", "namespace", f"namespace:{_ARCHIVE_UUID}", "archive", _ARCHIVE_UUID, None),
    }
    assert all(e.actor == "service:maintenance" for e in control.events)
    # The deadline that ran out and what the purge reclaimed; the action already says it was the trash's expiry.
    expired = (dropped + timedelta(days=7)).isoformat()
    assert {e.object_name: e.extra for e in control.events} == {
        p.id: {"expires_at": expired, "bytes_deleted": p.bytes_deleted, "tuples_revoked": p.tuples_revoked} for p in out.purged
    }
    # Claim-check: pointers, never data.
    assert all(len(json.dumps(e.extra)) < 512 for e in control.events)


# --------------------------------------------------------------------------- #
# LH-095: a permanent exclusion must read as permanent
# --------------------------------------------------------------------------- #


def test_a_second_refusal_counts_up_rather_than_looking_like_the_first(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """The whole point of the row: two refusals must be distinguishable from one.

    `attempts` accumulates and `last_refusal` is replaced, so the record answers both "how long has
    this been stuck" and "what is the current reason" — the second matters because a record can move
    between refusal causes (a store that answers again turns an unreadable location into a still-registered table).
    """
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
    """A record refused as still registered, whose refusal the catalog's door fails to note."""
    doors.routes["refusals"].mock(return_value=httpx.Response(503, json={"code": 17, "detail": "the control root is unreachable"}))
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    estate.reregister("team", "orders", location=location)
    return canonical, None


def _a_base_record_that_is_no_record(estate: _Estate, _doors: respx.MockRouter, _monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    """The first record's table has a base record that is no record (written by hand), which its purge reads before it
    deletes a byte; the second is an ordinary drop."""
    broken, location = estate.drop_recoverably("team", "a", dropped_at=_NOW - timedelta(days=60))
    record = estate.tmp_path / "control" / base_registry.record_key_for(location)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"bases": 7}))
    ordinary, _ = estate.drop_recoverably("team", "b", dropped_at=_NOW - timedelta(days=30))
    return broken, ordinary


def _a_row_read_the_database_does_not_answer(estate: _Estate, _doors: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    """The first record's read of which data directories its table's row holds is not answered by the catalog's
    database, as a statement timing out on that one read; the second is an ordinary drop."""
    broken, location = estate.drop_recoverably("team", "a", dropped_at=_NOW - timedelta(days=60))
    ordinary, _ = estate.drop_recoverably("team", "b", dropped_at=_NOW - timedelta(days=30))
    read = mod.directories_to_end

    def _unanswered_for_the_first(registry: base_registry.BaseRegistry, database: Database, at: str, *, uuid: str) -> list[base_registry.RecordedBase]:
        if at == location:
            raise ServiceUnavailableError("the catalog's database did not answer")
        return read(registry, database, at, uuid=uuid)

    monkeypatch.setattr(mod, "directories_to_end", _unanswered_for_the_first)
    return broken, ordinary


@pytest.mark.parametrize(
    ("arrange", "cause"),
    [
        pytest.param(_a_refusal_the_catalog_cannot_note, "still registered", id="a-refusal-the-catalog-cannot-note"),
        pytest.param(_a_row_read_the_database_does_not_answer, "ServiceUnavailableError", id="a-records-row-read-is-not-answered"),
        pytest.param(_a_base_record_that_is_no_record, "UnreadableBaseRecordError", id="a-records-purge-fails-on-a-store-record"),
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
    """The purge promises "never raises" by construction: a record whose purge fails, in any way, is that record's refusal
    naming its cause, the next record is purged, and the counters and the ``trash_purge`` result line are written for the
    run. A refusal the catalog's door fails to note is still the record's refusal, its bookkeeping the less important
    half."""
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


# --------------------------------------------------------------------------- #
# the dry run: see what reclamation WOULD do, before spending the permission
# --------------------------------------------------------------------------- #


def test_a_dry_run_names_what_it_would_purge_and_deletes_nothing(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """CONTRACT: with the dry run on and the purge OFF, the tick reports its plan and mutates nothing.

    The estate's rule is that a reclaimer earns its delete permission by first proving its report runs
    clean — but there was no way to SEE what spending that permission would cost. `enabled=false` lists
    nothing at all (it returns before the trash prefix is even read), so the only way to learn what the
    purge would do was to let it do it. That is the wrong order for the one irreversible operation this
    service performs.

    THE SAME CODE PATH, not a second implementation. The plan is produced by the real `_purge_one` with
    its real `check`, so what it reports is what would actually happen; a separate "preview" routine is
    a second mechanism that drifts from the one it is previewing, and the drift would be discovered by
    deleting the wrong thing.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    before = _fingerprint(tmp_path)

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False, trash_purge_dry_run=True))

    assert out.ran is True, f"the dry run never got past the gates: {out.reason}"
    assert out.dry_run is True
    assert out.due == 1
    assert [r.id for r in out.would_purge] == [canonical], f"the plan does not name the record: {out.would_purge}"
    assert out.purged == [], "a DRY run reported an actual purge"
    assert _fingerprint(tmp_path) == before, "the dry run mutated the estate"
    assert Path(location.removeprefix("file://")).is_dir(), "the dry run deleted the bytes"
    assert estate.record(canonical) is not None, "the dry run cleared the trash record"


def test_a_dry_run_does_not_write_the_refusal_memory_either(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """The subtlest way a dry run stops being dry: the refusal annotation.

    A refusal persists `attempts` and `last_refusal` onto the trash record, which is a WRITE. A preview
    that inflates the attempt count changes the very evidence an operator is previewing — and does it on
    the records that are stuck, i.e. exactly the ones being inspected. The refusal is still REPORTED;
    only the memory of it is withheld.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    estate.reregister("team", "orders", location=location)  # still registered: the refusal case

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False, trash_purge_dry_run=True))

    assert [r.id for r in out.refused] == [canonical], "the dry run hid the refusal it was meant to preview"
    record = estate.record(canonical)
    assert record is not None
    assert record["refusals"] == 0, f"the dry run wrote the refusal memory: {record}"


def test_the_dry_run_reports_the_same_gate_that_would_block_a_real_purge(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path
) -> None:
    """A preview that ignores the gates would promise reclamation the real purge refuses to perform.

    `report_is_clean` is the permission: on a drifting estate the purge does nothing, and that is the
    designed failure direction. The dry run must inherit it, so "it would purge nothing because the
    drift report is not clean" is a visible answer rather than an empty list that reads as "nothing to
    reclaim".
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))
    drifting = _clean_report()
    drifting.counts["ghost_projects"] = 1
    drifting.total = 1

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=False, trash_purge_dry_run=True), report=drifting)

    assert out.ran is False
    assert "NOT clean" in (out.reason or ""), out.reason
    assert out.would_purge == []


def test_the_dry_run_never_widens_a_real_purge(maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path) -> None:
    """Both flags on must still be a real purge — the dry run may only ever SUBTRACT capability.

    Stated as a gate because the opposite wiring is an easy mistake with a severe cost: a deployment
    that means to reclaim and quietly previews forever looks identical to a healthy one, and the backlog
    it is not draining is exactly what nobody notices.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders", dropped_at=datetime.now(UTC) - timedelta(days=30))

    out = _run(estate, settings=_settings(tmp_path, trash_purge_enabled=True, trash_purge_dry_run=True))

    assert out.dry_run is True, "the dry run flag was ignored when the purge was also enabled"
    assert out.purged == [], "the dry run performed a real purge"
    assert [r.id for r in out.would_purge] == [canonical]
    assert Path(location.removeprefix("file://")).is_dir(), "the dry run deleted the bytes"


def test_a_dry_run_tick_is_distinguishable_on_the_reclamation_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """CONTRACT: every reclamation counter point says whether the tick that produced it was a preview.

    Two failures ride on this, and both are silent. A dry run still counts its refusals, so without a
    dimension a preview's refusals are indistinguishable from a real pass's on a dashboard — the tick
    reports reclamation activity while reclaiming nothing. And an operator who sets `trashPurge: true`
    while `trashPurgeDryRun` is still on gets a PERMANENT preview: the flag wins by design, and nothing
    else in the estate — no metric dimension, no alert rule, no dashboard panel — would ever say so.
    The backlog it silently never drains is exactly what nobody notices.

    Asserted on the attributes reaching the counters, because the point of the dimension is that a
    query can split on it.
    """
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
    """CONTRACT: the reason names the categories inside `report.total`, never the non-gating ones.

    `report.total` deliberately excludes `NON_GATING_CATEGORIES` — `unreachable_namespaces` among them — because it
    is not a storage fact, cannot change which bytes the purge touches, and crucially HAS NO DOOR: no endpoint in
    the product removes or moves a namespace row no name reaches. That exclusion exists because gating on it would
    make the gate permanently unsatisfiable.

    The message did not inherit it. It listed every non-zero category, so an operator was pointed at
    work that cannot be done and that would not have unblocked the purge if it could. Measured on the
    live estate 2026-09-10:

        "NOT clean: 13 finding(s) across ['ghost_projects', 'orphan_buckets',
                                          'orphaned_annotation_tasks', 'unbound_namespaces']"

    13 = ghost_projects 1 + orphan_buckets 12. The other two contributed ZERO to the number they are
    listed beside — which is precisely the failure `NON_GATING_CATEGORIES`' own docstring names: "it
    hides the categories that DO matter behind a total that never falls." The total was fixed and the
    sentence an operator actually reads was not.
    """
    report = _clean_report()
    report.counts.update({"ghost_projects": 1, "orphan_buckets": 12, "unreachable_namespaces": 4})
    report.total = 13  # what `reconcile` computes: the gating categories only

    reason = mod.report_is_clean(report)

    assert reason is not None
    assert "ghost_projects" in reason and "orphan_buckets" in reason, reason
    assert "unreachable_namespaces" not in reason, f"the blocker names a non-gating category: {reason}"


def test_a_table_recovered_after_the_liveness_snapshot_is_still_refused(
    maintenance_database: Database, catalog_database: PostgresDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE RACE the neighbouring test does not drive, and the one the docstring promises to close.

    `test_a_recovered_id_is_REFUSED` registers the table BEFORE the tick, so the once-per-tick
    `live_ids` snapshot already contains it and the refusal ladder catches it on the first read. That
    proves the ladder works; it says nothing about WHEN the answer was computed.

    The real window is narrower and is the one `undrop` opens: the snapshot is taken once, before the
    loop, and every record is then checked against it. An undrop landing after that snapshot — a
    `register_table` at the same location, or the catalog's own re-register in the instant before it
    clears the record — is invisible to every later record in the same tick. Purge then revokes a LIVE
    table's grants and deletes its bytes, and answers 200.

    Driven deterministically rather than by timing: the undrop is re-registered from inside the snapshot's own read,
    right after it returns, which lands it exactly in the window. Nothing here is a sleep or a thread.
    """
    estate = _Estate(tmp_path, maintenance_database, catalog_database)
    canonical, location = estate.drop_recoverably("team", "orders")

    real_liveness = mod.liveness_across
    reads: list[None] = []

    def _snapshot_then_undrop(*args: Any, **kwargs: Any) -> Any:
        result = real_liveness(*args, **kwargs)
        if not reads:
            estate.reregister("team", "orders", location=location)  # the undrop lands mid-run, after the snapshot
        reads.append(None)
        return result

    monkeypatch.setattr(mod, "liveness_across", _snapshot_then_undrop)

    out = _run(estate)

    # THE TEST'S OWN PRECONDITION. If the mid-tick re-register had failed, the id would not be live and
    # purging it would be CORRECT — the assertions below would then be demanding the wrong behaviour.
    live_now = mod.manifest_liveness(estate.data_root, StorageOptions())
    assert live_now is not None and canonical in live_now.ids, f"the mid-tick undrop did not land; this test proves nothing: {live_now}"

    assert out.purged == [], f"purge reclaimed a table that was re-registered during the tick: {out.purged}"
    assert [(r.kind, r.id) for r in out.refused] == [("table", canonical)], out.refused
    assert "still registered" in out.refused[0].reason, out.refused[0].reason
