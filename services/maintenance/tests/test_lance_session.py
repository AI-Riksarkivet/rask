"""A `lance.dataset()` without a session makes caches of its own, which may grow to 1 GiB and 6 GiB.

The worker's pod has far less memory, so maintenance opens datasets under one session with small caches.
"""

from pathlib import Path

import lance
import pyarrow as pa

from maintenance.core.config import shared_lance_session
from maintenance.services import expiry, orphans
from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget


def _dataset(tmp_path: Path, rows: int = 8) -> str:
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"x": list(range(rows))}), uri, mode="create")
    # a few versions so the orphan walk has something to iterate
    for i in range(3):
        lance.write_dataset(pa.table({"x": [100 + i]}), uri, mode="append")
    return uri


def test_referenced_paths_walks_versions_on_the_head_dataset_cache(tmp_path: Path, monkeypatch) -> None:
    """The orphan scan reads every version of a table through `checkout_version`, which shares the open dataset's cache."""
    uri = _dataset(tmp_path)
    calls: list[str] = []
    real = lance.dataset

    def counting(uri_arg, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003 - test seam
        calls.append(str(uri_arg))
        return real(uri_arg, *args, **kwargs)

    monkeypatch.setattr(orphans.lance, "dataset", counting)
    referenced, count = orphans.referenced_paths_of(orphans.open_dataset(uri), uri)
    assert count >= 4 and referenced, "the walk saw the versions and files"
    assert len(calls) == 1, f"per-version REOPENS are back ({len(calls)} constructor calls) — the #102 N+1"


def test_expiry_threads_the_shared_session(tmp_path: Path, monkeypatch) -> None:
    uri = _dataset(tmp_path)
    seen: list[object] = []
    real = lance.dataset

    def recording(uri_arg, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003 - test seam
        seen.append(kwargs.get("session"))
        return real(uri_arg, *args, **kwargs)

    monkeypatch.setattr(expiry.lance, "dataset", recording)
    result = expiry.expire_versions(ExpiryTarget(uri=uri, storage_options={}), ExpiryPolicy(older_than=None, retain_versions=1))
    assert result.error is None
    assert seen and all(session is shared_lance_session() for session in seen), "expiry opened under a session of its own"
