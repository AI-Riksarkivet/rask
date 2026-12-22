"""A base maintenance's credential may not read is logged once per process, without a stack trace.

The store's policy answers the same for every dataset that declares the base. Any other failure of the probe may pass, so
it is logged each time with its traceback.
"""

import logging
from typing import cast

import pytest

from lakehouse.lancekit import features


class _Ref:
    """One declared base, shaped as `manifest_base_path_refs` returns them."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.is_dataset_root = False


class _Carrier:
    """A `FragmentCarrier` with no fragments; its bases come from the patched `manifest_base_path_refs`."""

    @property
    def _ds(self) -> object:
        raise AssertionError("the manifest seam was reached — this suite stubs `manifest_base_path_refs`")

    def get_fragments(self) -> list[object]:
        return []


@pytest.fixture(autouse=True)
def _a_cold_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts having reported nothing."""
    monkeypatch.setattr(features, "_REPORTED_BASE_DENIALS", set())


def _probe_denied(_path: str) -> bool:
    raise OSError("AWS Error ACCESS_DENIED during HeadObject operation: No response body")


def _probe_broken(_path: str) -> bool:
    raise OSError("connection reset by peer")


def _gather(monkeypatch: pytest.MonkeyPatch, probe, *, base: str = "s3://lance-catalog/models/") -> features.CompactionBases:
    monkeypatch.setattr(features, "manifest_base_path_refs", lambda _ds: [_Ref(base)])
    return features.gather_compaction_bases(cast("features.FragmentCarrier", _Carrier()), probe)


def test_a_denial_is_reported_once_per_base_however_many_datasets_declare_it(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=features.__name__):
        for _ in range(3):
            _gather(monkeypatch, _probe_denied, base="s3://lance-catalog/models/")
        _gather(monkeypatch, _probe_denied, base="s3://other-bucket/archive/")

    denials = [(r.__dict__["base"], r.exc_info) for r in caplog.records if r.message == "compaction_base_probe_denied"]
    assert denials == [("s3://lance-catalog/models/", None), ("s3://other-bucket/archive/", None)]


def test_a_transient_failure_keeps_its_traceback_and_repeats(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=features.__name__):
        for _ in range(3):
            _gather(monkeypatch, _probe_broken)

    failures = [r for r in caplog.records if r.exc_info is not None]
    assert len(failures) == 3, f"a transient probe failure was silenced or de-duplicated: {len(failures)}"


def test_the_refusal_is_unchanged_by_any_of_this(monkeypatch: pytest.MonkeyPatch) -> None:
    """A denied base stays unknown, which refuses the compaction; without that evidence a clone would be rewritten as a full copy."""
    gathered = _gather(monkeypatch, _probe_denied)

    assert [b.probed_dataset_root for b in gathered.bases] == [None], "the unknown was resolved to something"
    assert [b.probe_denied for b in gathered.bases] == [True], "the denial evidence was lost"
