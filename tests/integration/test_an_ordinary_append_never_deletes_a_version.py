"""A commit through a catalog door never deletes a version.

Lance deletes old versions inside any commit on a table whose config has `lance.auto_cleanup.*`, whatever hold is on
them. The catalog's doors never write that config and remove it before they commit. The test writes it directly.
"""

from typing import Literal

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials
from tests.integration.maintenance_vend_doors import CATALOG_URL, maintain_tier_door


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$armed$t"
_SCHEMA = pa.schema([("id", pa.int64())])
#: With this config one commit deletes every older version.
_ARMED: dict[str, str | None] = {"lance.auto_cleanup.interval": "1", "lance.auto_cleanup.older_than": "0s", "lance.auto_cleanup.retain_versions": "1"}


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64())}, schema=_SCHEMA)


def _append(client: TestClient, marker: int) -> None:
    response = client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(marker)), headers=ARROW)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("door", ["insert", "erasure", "maintenance/disarm"])
def test_door_commits_on_an_armed_table_keep_every_version(
    real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, door: Literal["insert", "erasure", "maintenance/disarm"]
) -> None:
    assert real_ns_client.post("/v1/namespace/lance_catalog$armed/create", json={}).status_code == 200
    created = real_ns_client.post(f"/v1/table/{TABLE}/create", content=encode_arrow_stream(_rows(1)), headers=ARROW)
    assert created.status_code == 200, created.text
    location = str(created.json()["location"])
    _append(real_ns_client, 2)
    lance.dataset(location).update_config(_ARMED)
    kept = {v["version"] for v in lance.dataset(location).versions()}

    # Two of the doors clear the config on every branch too, so they get a branch that has it.
    disarms_every_ref = door != "insert"
    if disarms_every_ref:
        lance.dataset(location).create_branch("work", lance.dataset(location).version)
        lance.dataset(location).checkout_version(("work", None)).update_config(_ARMED)
    if door == "erasure":
        erased = real_ns_client.post(f"/management/v1/table/{TABLE}/erasure", json={"predicate": "id = 2", "retain_days": 30})
        assert erased.status_code == 202, erased.text
    elif door == "maintenance/disarm":
        monkeypatch.setattr(credentials, "service_headers", lambda _settings: {})
        settings = MaintenanceSettings.model_validate({"s3_bucket": "unused", "catalog_url": CATALOG_URL})
        with maintain_tier_door(lambda _table: location, catalog=real_ns_client):
            answered = [credentials.disarm_cleanup(TABLE, settings, branch=ref).disarmed for ref in (None, "work")]
        assert answered == [sorted(_ARMED), sorted(_ARMED)]
    else:
        for marker in (10, 11, 12):
            _append(real_ns_client, marker)
    if disarms_every_ref:
        work = lance.dataset(location).checkout_version(("work", None)).config()
        assert not [key for key in work if key.startswith("lance.auto_cleanup.")], f"/{door} left the branch armed: {work}"

    after = lance.dataset(location)
    assert kept <= {v["version"] for v in after.versions()}, (
        f"a commit through /{door} deleted versions {sorted(kept - {v['version'] for v in after.versions()})}"
    )
    assert not [key for key in after.config() if key.startswith("lance.auto_cleanup.")], f"/{door} left the table armed: {after.config()}"
    assert sorted(after.to_table()["id"].to_pylist()) == ([1, 2, 10, 11, 12] if door == "insert" else [1, 2])
