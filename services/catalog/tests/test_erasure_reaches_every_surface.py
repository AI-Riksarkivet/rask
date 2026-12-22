"""An erasure's verification reaches main, every branch, every tag and the version history.

The user's job rewrites every ref first (`ErasureJob` in the conftest). A cleanup run before the branches are handled
would remove nothing.
"""

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from erasure_rig import SUBJECT, Erase, verify_heads

from catalog.services.erasure import Pin


_PREDICATE = "id = 1"


@pytest.fixture
def erasure_predicate() -> str:
    """`erase` erases by the subject's id, which the tables here carry beside `pii`."""
    return _PREDICATE


@pytest.fixture
def table(tmp_path: Path) -> str:
    """A table with two branches, a tag and history."""
    uri = str(tmp_path / "subjects")
    dataset = lance.write_dataset(pa.table({"id": pa.array([1, 2, 3, 4]), "pii": pa.array([SUBJECT, "bob", "carol", "dan"])}), uri)
    dataset.create_branch("work")
    dataset.create_branch("review")
    dataset.tags.create("pinned", dataset.version)
    return uri


@pytest.fixture
def pinned(tmp_path: Path) -> str:
    """A version the erasure cannot release: a clean tag keeps `work` v2, which stands on main v1's data file."""
    uri = str(tmp_path / "pinned")
    dataset = lance.write_dataset(pa.table({"id": pa.array([1, 2, 3, 4]), "pii": pa.array([SUBJECT, "bob", "carol", "dan"])}), uri)
    dataset.create_branch("work").delete(_PREDICATE)
    lance.dataset(uri).tags.create("trained", ("work", 2))
    return uri


@pytest.mark.parametrize("branch", ["work", "review"])
def test_a_branch_the_job_leaves_is_named_and_the_others_are_clean(table: str, branch: str, erasure_job: Any) -> None:  # noqa: ANN401 — conftest.ErasureJob
    job = erasure_job(table, _PREDICATE)
    for ref in ("work", "review", None):
        if ref != branch:
            job.delete(ref)
            job.compact(ref)

    report = verify_heads(table, _PREDICATE)

    owed = sorted(s.surface for s in report.surfaces if s.outcome == "failed" and s.surface.startswith(("main", "branch:", "compact:", "index:")))
    assert (owed, report.settled) == ([f"branch:{branch}"], False), [(s.surface, s.outcome) for s in report.surfaces]


def test_one_failed_surface_does_not_stop_the_others(table: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """Stopping at the first error would leave the caller, who has a deadline, unable to say what is left."""
    broken = type(lance.dataset(table).tags)

    def _boom(self: Any, name: str) -> None:
        raise RuntimeError("tag store unavailable")

    monkeypatch.setattr(broken, "delete", _boom)
    report = erase(table)

    assert (report.complete, report.settled) == (False, False)
    assert [s.outcome for s in report.surfaces if s.surface in ("main", "history:main")] == ["clean", "reclaimed"], "main was skipped because a tag failed"
    assert Pin(ref="tag:pinned", holds="main@1") in report.pinned_by, "the tag whose delete failed still holds main v1"


def test_retention_is_honoured_rather_than_forced_to_zero(table: str, erase: Erase) -> None:
    """The obligation stays open while the requester's window keeps a version holding the subject."""
    report = erase(table, retention=timedelta(days=3650))

    assert (report.versions_reclaimed, report.settled) == (0, False)
    assert "main@1" in report.held_by_retention


def test_the_window_is_judged_against_the_cutoff_the_cleanup_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """Lance's cleanup takes its cutoff when it is called, so an instant taken earlier would misplace a version.

    The cleanup is slowed here until main v1 is older than its cutoff. Only the tag whose delete failed keeps v1, and the
    report must not say the window does too.
    """
    uri = str(tmp_path / "window")
    lance.write_dataset(pa.table({"id": pa.array([1, 2]), "pii": pa.array([SUBJECT, "bob"])}), uri)
    lance.dataset(uri).tags.create("pinned", 1)
    stamp = lance.dataset(uri).versions()[0]["timestamp"]
    assert isinstance(stamp, datetime)
    committed = stamp.astimezone(UTC)
    cleanup = lance.LanceDataset.cleanup_old_versions

    def _slow(self: lance.LanceDataset, *args: Any, **kwargs: Any) -> Any:
        time.sleep(2)
        return cleanup(self, *args, **kwargs)

    def _boom(self: Any, name: str) -> None:
        raise RuntimeError("tag store unavailable")

    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _slow)
    monkeypatch.setattr(type(lance.dataset(uri).tags), "delete", _boom)
    report = erase(uri, retention=datetime.now(UTC) - committed + timedelta(seconds=1))

    assert report.residual_versions == ["main@1"], "the failed tag delete must keep v1 for this to be the right test"
    assert (report.pinned_by, report.held_by_retention) == ([Pin(ref="tag:pinned", holds="main@1")], [])


def test_a_tag_the_erasure_already_removed_is_not_named(pinned: str, erase: Erase) -> None:
    """Naming a dropped tag would make following `pinned_by` fail."""
    lance.dataset(pinned).tags.create("snapshot", 1)

    report = erase(pinned)

    assert "snapshot" not in lance.dataset(pinned).tags.list(), "step 2 must drop the tag for this to be the right test"
    assert [pin.ref for pin in report.pinned_by] == ["tag:trained"]


def test_a_tag_that_never_held_the_subject_is_retained(tmp_path: Path, erase: Erase) -> None:
    """A tag is how a training run records the exact data it saw, and a dropped one cannot be recovered."""
    uri = str(tmp_path / "tagged")
    dataset = lance.write_dataset(pa.table({"id": pa.array([1, 2]), "pii": pa.array([SUBJECT, "bob"])}), uri)
    dataset.tags.create("holds-the-subject", dataset.version)
    dataset.delete(_PREDICATE)
    clean = lance.dataset(uri)
    clean.tags.create("trained-on-this", clean.version)

    report = erase(uri)

    tags = lance.dataset(uri).tags.list()
    assert "trained-on-this" in tags, "a tag pinning a version without the subject was destroyed"
    assert "holds-the-subject" not in tags, "a tag pinning the subject survived and keeps the version alive"
    assert any(s.surface == "tag:trained-on-this" and s.outcome == "retained" for s in report.surfaces)


def test_an_unreadable_tag_is_dropped_rather_than_assumed_clean(table: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """Otherwise an erasure would silently keep the very versions it could not inspect."""
    import catalog.services.erasure as module

    monkeypatch.setattr(module, "_answers", lambda *_args, **_kwargs: None)
    report = erase(table)

    assert any(s.surface == "tag:pinned" and s.outcome == "untagged" for s in report.surfaces)


def test_a_retained_tag_does_not_break_reclamation(tmp_path: Path, erase: Erase) -> None:
    """Lance's `cleanup_old_versions` by default refuses the whole call when a tagged version falls in its range."""
    uri = str(tmp_path / "mixed")
    dataset = lance.write_dataset(pa.table({"id": pa.array([2]), "pii": pa.array(["bob"])}), uri)
    dataset.tags.create("trained-on-v1", dataset.version)  # the subject is not here yet
    lance.write_dataset(pa.table({"id": pa.array([1]), "pii": pa.array([SUBJECT])}), uri, mode="append")

    report = erase(uri)

    assert [s.outcome for s in report.surfaces if s.surface == "history:main"] == ["reclaimed"]
    assert "trained-on-v1" in lance.dataset(uri).tags.list(), "the clean tag had to survive for this to be the right test"
    assert report.complete is True, [(s.surface, s.outcome, s.detail) for s in report.surfaces]


def test_erasure_reclaims_a_subjects_blob_sidecar_with_its_version(tmp_path: Path, erase: Erase) -> None:
    # A row delete leaves the payload in `data/<stem>/*.blob`. Lance's cleanup takes that file with its data file.
    from lance import blob_array

    uri = str(tmp_path / "blobs")
    big = b"A" * (5 * 1024 * 1024)
    lance.write_dataset(pa.table({"id": pa.array([1, 2]), "payload": blob_array([big, b"B" * (5 * 1024 * 1024)])}), uri, data_storage_version="2.2")
    assert list(Path(uri).rglob("*.blob")), "the fixture produced no sidecar — raise the payload past the dedicated threshold"

    report = erase(uri)

    assert report.complete is True, [(s.surface, s.outcome, s.detail) for s in report.surfaces]
    assert report.bytes_reclaimed > 1024 * 1024, f"only {report.bytes_reclaimed} bytes freed — the sidecar was left behind"
