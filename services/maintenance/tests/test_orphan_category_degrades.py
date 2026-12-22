"""One storage failure must not cost the whole drift report.

What could not be checked is named as unavailable, with the reason, and the other categories still report.
"""

from pathlib import Path
from typing import Any

import pyarrow.fs as pafs
import pytest
from pydantic import SecretStr
from tests.postgres_fixtures import OpenedPool

from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services import reconcile as mod


class _NoBuckets:
    """A store that lists no bucket, so that `orphan_buckets` can be checked."""

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": []}


def _run(tmp_path: Path, maintenance: OpenedPool) -> mod.ReconcileReport:
    settings = MaintenanceSettings(
        s3_bucket="lance-catalog",
        # An empty key would fail in Lance's store client before the injected fault is reached.
        s3_access_key_id="unit",
        s3_secret_access_key=SecretStr("unit"),
    )
    (tmp_path / "control").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return maintenance.run(
        mod.reconcile_walking,
        settings,
        None,
        control_root=f"file://{tmp_path / 'control'}",
        namespace_root=f"file://{tmp_path / 'data'}",
        bucket_client=_NoBuckets(),
    ).report


def test_a_filesystem_that_cannot_be_built_degrades_the_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened_maintenance_pool: OpenedPool) -> None:
    real = mod.fs_and_base

    def _boom(uri: str, storage_options: StorageOptions) -> tuple[pafs.FileSystem, str]:
        # Fails for the walk alone. The registry readers call this helper too, with `file://` locations.
        if uri.startswith("s3://"):
            raise OSError("endpoint refused the connection")
        return real(uri, storage_options)

    monkeypatch.setattr(mod, "fs_and_base", _boom)

    report = _run(tmp_path, opened_maintenance_pool)

    assert {"unregistered_datasets", "absent_datasets"}.isdisjoint(report.counts), "a category whose walk blew up must not report a count"
    assert {"unregistered_datasets", "absent_datasets"} <= {u.category for u in report.unavailable}
    assert report.counts["orphan_buckets"] == 0, "the store categories that already completed must survive"
    assert [(note.source, "endpoint refused the connection" in note.reason) for note in report.incomplete] == [("storage:lance-catalog", True)]
