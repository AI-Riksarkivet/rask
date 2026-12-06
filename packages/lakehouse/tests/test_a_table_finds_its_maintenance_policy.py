"""How a table finds its maintenance policy: its own record, else the nearest of its namespaces', else its project's
by bucket, else none (#50, #84)."""

from typing import Any

import pytest

from lakehouse.records import maintenance_policies as mp
from tests import seeding


TABLE_UUID = "0b1e5c1a-0000-4000-8000-000000000001"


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


def test_resolve_precedence_table_beats_namespace_beats_project_beats_none() -> None:
    # CONTRACT (#84): resolution order is table -> nearest namespace -> project bucket -> None
    # (global defaults). The project tier is strictly the LAST fallback.
    records = [
        _policy(id_="cleaned$features", uuid="t-features", retention_days=1),
        _policy(kind="namespace", id_="cleaned", uuid="ns-cleaned", retention_days=30),
        _policy(kind="namespace", id_="cleaned$deep", uuid="ns-deep", retention_days=10),
        _project_policy(buckets=["acme-wh", "acme-wh2"], retention_days=90),
    ]
    hit = mp.resolve_policy(records, "s3://acme-wh/t-features", table_uuid="t-features", namespace_uuids=["ns-cleaned"])
    assert hit is not None and hit.settings.retention_days == 1  # table beats namespace beats project
    hit = mp.resolve_policy(records, "s3://acme-wh/t-other", table_uuid="t-other", namespace_uuids=["ns-cleaned"])
    assert hit is not None and hit.settings.retention_days == 30  # namespace beats project
    hit = mp.resolve_policy(records, "s3://acme-wh/t-other", table_uuid="t-other", namespace_uuids=["ns-cleaned", "ns-deep"])
    assert hit is not None and hit.settings.retention_days == 10  # the nearest of its namespaces (ancestors outermost first)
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
