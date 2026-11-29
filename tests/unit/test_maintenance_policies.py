"""#50 maintenance policies — the sweep's policy resolution and cadence, and the protection proof.

The cadence stamps round-trip against a local filesystem root (``fs_and_base`` falls back to the local FS).
The tag-protection test is real Lance, not a mock: it pins the load-bearing claim that a tag-pinned
version survives any retention policy (``cleanup_old_versions`` exempts tagged versions), because the
whole feature is unsafe if that ever regresses.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest

from lakehouse.records import maintenance_policies as mp
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions
from maintenance.services.plan import cadence_skip
from tests import seeding


TABLE_UUID = "0b1e5c1a-0000-4000-8000-000000000001"
_STAMPED = datetime(2026, 7, 16, tzinfo=UTC)


def _policy(kind: str = "table", id_: str = "db$t", uuid: str = TABLE_UUID, **fields: Any) -> mp.PolicyRecord:
    return seeding.policy({"kind": kind, "id": id_, "uuid": uuid, "compact_enabled": True, **fields})


def _project_policy(id_: str = "acme", buckets: list[str] | None = None, **fields: Any) -> mp.PolicyRecord:
    # #84 shape: no uuid — a project record matches by its warehouse BUCKETS (resolved at set time).
    return seeding.policy(
        {
            "kind": "project",
            "id": id_,
            "buckets": buckets if buckets is not None else ["acme-wh"],
            "compact_enabled": True,
            **fields,
        }
    )


def test_a_stamp_paces_only_its_dataset_under_the_policy_that_took_it(tmp_path: Path) -> None:
    # CONTRACT (audit 2026-07-16): a per-policy stamp let the first dataset in discovery order starve every sibling, so
    # each dataset (a branch is one of its own under its table's uuid) keeps its own; and a stamp taken under another
    # policy paces nothing, since the policy that governs now has not maintained it ([[LH-562]]).
    root = str(tmp_path)
    record = _policy(kind="namespace", id_="cleaned", uuid="ns-cleaned", compact_interval_hours=6)
    main, branch = f"s3://bkt/{TABLE_UUID}", f"s3://bkt/{TABLE_UUID}/tree/work"
    mp.write_state(root, StorageOptions(), record, table_uuid=TABLE_UUID, uri=main, at=_STAMPED)
    replaced = _policy(compact_interval_hours=6)
    read = [
        mp.read_state(root, StorageOptions(), record, table_uuid=TABLE_UUID, uri=main),
        mp.read_state(root, StorageOptions(), record, table_uuid=TABLE_UUID, uri=branch),
        mp.read_state(root, StorageOptions(), replaced, table_uuid=TABLE_UUID, uri=main),
    ]
    assert read == [_STAMPED, None, None]


def test_resolve_precedence_table_over_namespace_over_none() -> None:
    # The table's own record wins; else the NEAREST ancestor namespace's (ancestors outermost first); else none.
    records = [
        _policy(kind="namespace", id_="cleaned", uuid="ns-cleaned", retention_days=30),
        _policy(kind="namespace", id_="cleaned$deep", uuid="ns-deep", retention_days=10),
        _policy(id_="cleaned$features", uuid="t-features", retention_days=1),
    ]
    hit = mp.resolve_policy(records, "s3://bkt/t-features", table_uuid="t-features", namespace_uuids=["ns-cleaned", "ns-deep"])
    assert hit is not None and hit.settings.retention_days == 1
    hit = mp.resolve_policy(records, "s3://bkt/t-other", table_uuid="t-other", namespace_uuids=["ns-cleaned", "ns-deep"])
    assert hit is not None and hit.settings.retention_days == 10
    hit = mp.resolve_policy(records, "s3://bkt/t-other", table_uuid="t-other", namespace_uuids=["ns-cleaned"])
    assert hit is not None and hit.settings.retention_days == 30
    assert mp.resolve_policy(records, "s3://bkt/t-elsewhere", table_uuid="t-elsewhere", namespace_uuids=["ns-served"]) is None


def test_resolve_precedence_table_beats_namespace_beats_project_beats_none() -> None:
    # CONTRACT (#84): resolution order is table -> nearest namespace -> project bucket -> None
    # (global defaults). The project tier is strictly the LAST fallback.
    records = [
        _policy(id_="cleaned$features", uuid="t-features", retention_days=1),
        _policy(kind="namespace", id_="cleaned", uuid="ns-cleaned", retention_days=30),
        _project_policy(buckets=["acme-wh", "acme-wh2"], retention_days=90),
    ]
    hit = mp.resolve_policy(records, "s3://acme-wh/t-features", table_uuid="t-features", namespace_uuids=["ns-cleaned"])
    assert hit is not None and hit.settings.retention_days == 1  # table beats namespace beats project
    hit = mp.resolve_policy(records, "s3://acme-wh/t-other", table_uuid="t-other", namespace_uuids=["ns-cleaned"])
    assert hit is not None and hit.settings.retention_days == 30  # namespace beats project
    hit = mp.resolve_policy(records, "s3://acme-wh/t-events", table_uuid="t-events", namespace_uuids=["ns-raw"])
    assert hit is not None and hit.settings.retention_days == 90  # project catches the rest of its buckets
    hit = mp.resolve_policy(records, "s3://acme-wh2/t-x", table_uuid="t-x", namespace_uuids=[])
    assert hit is not None and hit.settings.retention_days == 90  # every bucket in the record is covered
    assert mp.resolve_policy(records, "s3://other-wh/t-x", table_uuid="t-x", namespace_uuids=[]) is None  # cross-bucket never matches
    # A bucket-NAME prefix must not match ("acme-wh2" covered explicitly above; "acme-whx" is not).
    assert mp.resolve_policy(records, "s3://acme-whx/t-x", table_uuid="t-x", namespace_uuids=[]) is None


def test_resolve_overlapping_project_claims_warns_and_matches_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Mallory layer 3 (audit 2026-07-23): two DISTINCT project records both claiming one bucket is a
    # contested registry — first-encountered-wins would let record ordering decide whose retention
    # policy destroys whose version history. The project tier must resolve to NO match, with a warning;
    # a table/namespace match above the tier, and a single uncontested claim, keep resolving.
    contested = [
        _project_policy(id_="acme", buckets=["shared-bkt"], retention_days=365),
        _project_policy(id_="evil", buckets=["shared-bkt", "evil-wh"], retention_days=1),
    ]
    with caplog.at_level("WARNING", logger="lakehouse.records.maintenance_policies"):
        assert mp.resolve_policy(contested, "s3://shared-bkt/t", table_uuid="t", namespace_uuids=["ns-db"]) is None
    assert any(r.message == "maintenance_policy_project_overlap" for r in caplog.records)
    # The uncontested bucket in the same records still resolves its (single) claimant.
    hit = mp.resolve_policy(contested, "s3://evil-wh/t", table_uuid="t", namespace_uuids=["ns-db"])
    assert hit is not None and hit.id == "evil"
    # A namespace record shadows the project tier entirely — the overlap never reaches it.
    shadowed = [_policy(kind="namespace", id_="db", uuid="ns-db", retention_days=7), *contested]
    hit = mp.resolve_policy(shadowed, "s3://shared-bkt/t", table_uuid="t", namespace_uuids=["ns-db"])
    assert hit is not None and hit.settings.retention_days == 7


def test_resolve_matches_a_table_by_its_uuid_never_by_its_name() -> None:
    # CONTRACT (ADR 0173 §8, [[LH-523]]): a record governs the object whose uuid it carries. A table created
    # later under the name a record was set for holds none of it, and a renamed table keeps its own.
    records = [_policy(id_="db1$users", uuid="t-old", retention_days=1)]
    assert mp.resolve_policy(records, "s3://bkt/t-new", table_uuid="t-new", namespace_uuids=["ns-db1"]) is None
    hit = mp.resolve_policy(records, "s3://bkt/t-old", table_uuid="t-old", namespace_uuids=["ns-elsewhere"])
    assert hit is not None and hit.settings.retention_days == 1


def _settings(tmp_path: Path) -> MaintenanceSettings:
    return MaintenanceSettings.model_validate(
        {
            "s3_endpoint": "",
            "s3_access_key_id": "x",
            "s3_secret_access_key": "x",
            "policy_root": str(tmp_path),
            # The control root too: a unit test that reaches for the shipped default bucket is the defect.
            "control_root": str(tmp_path),
        }
    )


def test_the_cadence_skips_inside_the_interval(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    now = datetime.now(UTC)
    uri = "s3://bkt/u1_db$t"

    cadenced = _policy(compact_interval_hours=6)
    # No stamp yet → maintain (an absent/lost stamp must never silence maintenance).
    assert cadence_skip(cadenced, settings=settings, table_uuid=TABLE_UUID, uri=uri, now=now) is None
    # Fresh stamp → skip; stale stamp → maintain.
    mp.write_state(str(tmp_path), StorageOptions(), cadenced, table_uuid=TABLE_UUID, uri=uri, at=now - timedelta(hours=1))
    assert cadence_skip(cadenced, settings=settings, table_uuid=TABLE_UUID, uri=uri, now=now) == "policy_interval"
    mp.write_state(str(tmp_path), StorageOptions(), cadenced, table_uuid=TABLE_UUID, uri=uri, at=now - timedelta(hours=7))
    assert cadence_skip(cadenced, settings=settings, table_uuid=TABLE_UUID, uri=uri, now=now) is None


def test_tag_pinned_version_survives_any_retention_policy(tmp_path: Path) -> None:
    # CONTRACT (the goal's protection clause): retention never removes anything a tag pins, and a tag an old version
    # carries does not stop the pass from reclaiming the untagged ones beside it. Driven with real Lance, under a write
    # credential: a pass holding none reclaims nothing at all.
    uri = str(tmp_path / "ds")
    table = pa.table({"n": pa.array([1], pa.int64())})
    lance.write_dataset(table, uri, mode="overwrite")  # v1
    lance.write_dataset(table, uri, mode="append")  # v2
    lance.write_dataset(table, uri, mode="append")  # v3
    lance.dataset(uri).tags.create("blessed", 1)

    result = expire_versions(ExpiryTarget(uri=uri, storage_options={}, write_options={}), ExpiryPolicy(older_than=None, retain_versions=1))
    assert result.error is None, result.error

    ds = lance.dataset(uri)
    assert sorted(entry["version"] for entry in ds.versions()) == [1, 3], "the tagged version and the head stay; the untagged one between them goes"
    assert (ds.count_rows(), lance.dataset(uri, version=1).count_rows()) == (3, 1)


def test_a_partial_policy_update_preserves_fields_it_did_not_mention(tmp_path: Any) -> None:
    """The destructive round-trip an audit found: `put_policy` overwrites the whole record, so a
    client that read a policy, changed one knob and sent it back wrote the model's DEFAULTS over
    every field it never mentioned — silently clearing `scan_batch_size` (the compaction memory
    bound, ~15 GB/thread without it on raw page rows) and a `cleanup_enabled=False` legal hold.
    The lakehouse form does exactly that, and its own comment states the belief this makes true: an
    omitted knob means INHERIT."""
    from catalog.api.v1.endpoints.policies import _record
    from catalog.schemas import PolicyRequest

    stored = _record("table", "raw$pages", PolicyRequest(scan_batch_size=64, cleanup_enabled=False), existing=None, uuid=TABLE_UUID)
    assert stored.stored()["scan_batch_size"] == 64

    # A later save that only flips compaction off — exactly what the form sends.
    updated = _record("table", "raw$pages", PolicyRequest(compact_enabled=False), existing=stored, uuid=TABLE_UUID)

    assert updated.stored()["compact_enabled"] is False, "the field the caller DID set must apply"
    assert updated.stored()["scan_batch_size"] == 64, "the memory bound was silently cleared"
    assert updated.stored()["cleanup_enabled"] is False, "the legal hold was silently lifted"
