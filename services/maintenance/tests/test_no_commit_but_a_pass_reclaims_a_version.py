"""A table with `lance.auto_cleanup.*` keys is armed: any writer's commit may delete its old versions, a legal hold or not.

No audit record is made of that, so a pass asks the catalog to remove the keys.
"""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import lance
import pyarrow as pa
import pytest
import respx
from tests.vend_answers import vended

from maintenance.core.config import MaintenanceSettings
from maintenance.services.expiry import DatasetResult
from maintenance.services.plan import DatasetPlan


CATALOG = "http://catalog.test"
#: The keys of an armed table. pylance's own `disable_auto_cleanup` leaves `retain_versions` behind.
_ARMED: dict[str, str | None] = {"lance.auto_cleanup.interval": "1", "lance.auto_cleanup.older_than": "0s", "lance.auto_cleanup.retain_versions": "1"}


pytestmark = pytest.mark.usefixtures("catalog_calls_carry_no_identity")


def _armed_table(tmp_path: Path) -> str:
    uri = str(tmp_path / "t.lance")
    table = pa.table({"id": pa.array([1, 2], pa.int64())})
    lance.write_dataset(table, uri, data_storage_version="2.2", enable_stable_row_ids=True)
    lance.write_dataset(table, uri, mode="append")
    lance.dataset(uri).update_config(_ARMED)
    return uri


def _auto_cleanup_keys(uri: str) -> dict[str, str]:
    return {k: v for k, v in lance.dataset(uri).config().items() if k.startswith("lance.auto_cleanup.")}


def _vend_covering(uri: str) -> httpx.Response:
    """The catalog's credential for the table at `uri`, which lets a pass delete."""
    options = {"aws_access_key_id": "VENDED", "aws_secret_access_key": "vended-secret"}
    return httpx.Response(200, json=vended(options, location=uri))


def test_a_pass_has_the_catalog_disarm_an_armed_table_and_commits_nothing_itself(tmp_path: Path, maintain_one: Callable[..., DatasetResult]) -> None:
    """Removing the keys is a commit, which only the catalog may make. The catalog here answers without acting, so the
    table's version moves only if the pass commits something itself."""
    uri = _armed_table(tmp_path)
    version = lance.dataset(uri).version
    settings = MaintenanceSettings.model_validate({"s3_bucket": "unused", "catalog_url": CATALOG})

    with respx.mock(assert_all_called=False) as door:
        door.post(f"{CATALOG}/management/v1/table/db$t/credentials", params={"tier": "maintain"}).mock(return_value=_vend_covering(uri))
        disarm = door.post(f"{CATALOG}/management/v1/table/db$t/maintenance/disarm").mock(
            return_value=httpx.Response(200, json={"version": version + 1, "disarmed": sorted(_ARMED)})
        )
        result = maintain_one(uri, settings, plan=DatasetPlan(older_than=timedelta(0)))

    assert (disarm.call_count, dict(disarm.calls.last.request.url.params), result.error) == (1, {}, None)
    assert (lance.dataset(uri).version, _auto_cleanup_keys(uri)) == (version, _ARMED)


def test_a_held_table_keeps_its_keys_and_its_history(tmp_path: Path, maintain_one: Callable[..., DatasetResult]) -> None:
    """A hold keeps every version. The catalog gives a pass no credential for a held table, so the pass asks for nothing.
    The catalog removes the keys itself before the next commit it makes there."""
    uri = _armed_table(tmp_path)
    versions = {version["version"] for version in lance.dataset(uri).versions()}
    settings = MaintenanceSettings.model_validate({"s3_bucket": "unused", "catalog_url": CATALOG})

    with respx.mock(assert_all_called=False) as door:
        vend = door.post(f"{CATALOG}/management/v1/table/db$t/credentials", params={"tier": "maintain"}).mock(return_value=_vend_covering(uri))
        disarm = door.post(f"{CATALOG}/management/v1/table/db$t/maintenance/disarm").mock(return_value=httpx.Response(200, json={"version": 1}))
        result = maintain_one(uri, settings, plan=DatasetPlan(older_than=timedelta(0), cleanup_enabled=False))

    assert (_auto_cleanup_keys(uri), vend.called, disarm.called, result.old_versions_removed) == (_ARMED, False, False, 0)
    assert versions <= {version["version"] for version in lance.dataset(uri).versions()}, "a version the held table kept is gone"
