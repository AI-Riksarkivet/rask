"""A process budgets no more Lance cache than the memory limit of the container it runs in, or it is killed once the cache fills."""

from pathlib import Path

import lance
import pyarrow as pa
import pytest

from lakehouse.lancekit import lance_session
from lakehouse.lancekit.lance_session import cache_budget_bytes


def test_an_unlimited_container_gets_no_derived_budget(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cgroup file reads `max` where there is no limit; the caller then keeps its configured value."""
    limit = tmp_path / "memory.max"
    limit.write_text("max\n")
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", limit)
    assert cache_budget_bytes() is None


def test_no_cgroup_at_all_is_not_an_error(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", tmp_path / "absent")
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V1", tmp_path / "absent-too")
    assert cache_budget_bytes() is None


def test_the_budget_clamps_a_configured_cap_it_cannot_afford(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """384 MiB of cache configured in a 512 MiB container is cut to half the limit, in the proportion the operator set."""
    from lakehouse.lancekit.lance_session import affordable_cache_bytes

    limit = tmp_path / "memory.max"
    limit.write_text("536870912\n")  # 512Mi
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", limit)

    metadata, index = affordable_cache_bytes(128 << 20, 256 << 20, fraction=0.5)
    assert metadata + index <= 536870912 // 2, "the clamped total still exceeds the affordable share"
    assert metadata < (128 << 20) and index < (256 << 20), "nothing was clamped"
    assert index == pytest.approx(metadata * 2, rel=0.01)


def test_a_cap_that_already_fits_is_left_alone(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lakehouse.lancekit.lance_session import affordable_cache_bytes

    limit = tmp_path / "memory.max"
    limit.write_text("2147483648\n")  # 2Gi
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", limit)

    assert affordable_cache_bytes(128 << 20, 256 << 20, fraction=0.5) == (128 << 20, 256 << 20)


def test_the_limit_is_re_read_and_never_cached(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kubernetes can resize a pod in place, so the limit may change without a restart."""
    limit = tmp_path / "memory.max"
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", limit)

    limit.write_text("536870912\n")  # 512Mi
    assert cache_budget_bytes(fraction=0.5) == 536870912 // 2

    limit.write_text("2147483648\n")  # resized to 2Gi, no restart
    assert cache_budget_bytes(fraction=0.5) == 2147483648 // 2, "the budget was memoised across a resize"


def test_the_evidence_session_is_held_to_its_own_small_bound(tmp_path: Path) -> None:
    """A read of every version of a table opens a session beside the shared one, which alone has the container's cache budget.

    At the shared session's caps, reading these 251 versions held 23.5 MB (pylance 12.0.0).
    """

    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"id": list(range(100))}), uri)
    for start in range(100, 25_100, 100):
        lance.write_dataset(pa.table({"id": list(range(start, start + 100))}), uri, mode="append")

    session = lance_session.fresh_session()
    root = lance.dataset(uri, session=session)
    for entry in root.versions():
        root.checkout_version(entry["version"]).count_rows(filter="id = -1")

    assert session.size_bytes() <= 16 << 20, f"{session.size_bytes()} bytes held by one evidence session"
