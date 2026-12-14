"""An erasure's verification asks the GC door's gates of every ref before reclaiming it.

The GC door refuses a dataset whose manifest carries a flag its reclaim has not been checked against
(``maintenance.require_reclaimable``, which asks the sweep's ``describe_gc_unsupported_flags``). The
verification reclaims every clean ref through that ref's own handle, so it refuses the same way and says so
per ref. Like every reclaim, it reclaims nothing while a write of the table's tags or branches holds its history
([[LH-308]]). The job's compaction is ``version/create``'s to judge (``maintenance.require_compactable``, ADR
0162), so nothing here compacts.
"""

import inspect
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import lance
import lance_namespace
import pytest
from erasure_rig import PREDICATE, SUBJECT, erasure_doors, rows
from fastapi.testclient import TestClient

from catalog.api.dependencies import get_storage_options
from catalog.api.v1.endpoints import erasure as door
from catalog.core.identifiers import with_minted_uuid
from catalog.services.erasure import ErasureReport, ref_heads, verify
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.records import history_holds
from lakehouse.records.control_root import ControlRoot
from lakehouse.records.history_holds import TableHistory
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged
from tests.postgres_server import PostgresDatabase


def test_a_table_mixing_file_versions_is_not_reclaimed_on_any_ref(tmp_path: Path, erasure_job: Any) -> None:  # noqa: ANN401 — conftest.ErasureJob
    """pylance 12 stamps reader flag 256 on an append at another file version, and no operation removes it, so
    every maintenance gate refuses the table: no reclaim here has been checked against that layout."""
    uri = str(tmp_path / "mixed")
    lance.write_dataset(rows("alice", "bob", "carol", "dan"), uri, data_storage_version="2.1", enable_stable_row_ids=True, max_rows_per_file=2)
    lance.write_dataset(rows("eve"), uri, mode="append", data_storage_version="2.2")
    lance.dataset(uri).create_branch("work")
    recorded = ref_heads(lance.dataset(uri))
    erasure_job(uri, PREDICATE).run()

    report = verify(
        lance.dataset(uri),
        storage_options=StorageOptions(),
        reopen=lambda: lance.dataset(uri),
        table="t",
        predicate=PREDICATE,
        retention=timedelta(0),
        trusted=recorded,
        history=None,
        derived=list,
    )

    history = {s.surface: (s.outcome, s.detail) for s in report.surfaces if s.surface.startswith("history:")}
    assert {surface: outcome for surface, (outcome, _) in history.items()} == {"history:main": "failed", "history:work": "failed"}
    assert all("256 (mixed data file versions)" in detail for _, detail in history.values()), history
    assert (report.complete, report.settled) == (False, False)


def _versions(uri: str) -> dict[str, list[int]]:
    """Each ref's retained versions."""
    return {ref: [int(v["version"]) for v in lance.dataset(uri).checkout_version((ref, None)).versions()] for ref in ("main", "work")}


def test_no_ref_is_reclaimed_while_a_ref_write_holds_the_tables_history(
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
    postgres_database: PostgresDatabase,
) -> None:
    """Lance reads the refs once per reclaim, so a tag or branch written meanwhile could pin a version it deletes; the
    verification reclaims no ref, says so per ref, and leaves the obligation open for the next verification."""
    uri = str(tmp_path / "subjects")
    lance.write_dataset(rows("alice", "bob"), uri, data_storage_version="2.2", enable_stable_row_ids=True)
    lance.dataset(uri).create_branch("work")
    recorded = ref_heads(lance.dataset(uri))
    erasure_job(uri, PREDICATE).run()
    versions = _versions(uri)
    table_uuid = "0b5d8a8c-2f6e-4d1a-9c3b-7e1f0a2d4c6b"
    seeding.put_table(postgres_database.url, table_uuid, name="lance_catalog$db$t", location=uri)
    seeding.put_history_hold(postgres_database.url, table_uuid, work="refs")
    history = TableHistory(database=catalog_pool, table_uuid=table_uuid)

    report = verify(
        lance.dataset(uri),
        storage_options=StorageOptions(),
        reopen=lambda: lance.dataset(uri),
        table="t",
        predicate=PREDICATE,
        retention=timedelta(0),
        trusted=recorded,
        history=history,
        derived=list,
    )

    outcomes = {s.surface: s.outcome for s in report.surfaces if s.surface.startswith("history:")}
    assert outcomes == {"history:main": "failed", "history:work": "failed"}, report.surfaces
    assert _versions(uri) == versions, "a reclaim ran while a ref write held the history"
    assert report.settled is False


def test_a_reclaim_whose_hold_is_lost_part_way_reclaims_no_further_ref(  # noqa: PLR0913 — the fixtures
    tmp_path: Path,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
    postgres_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hold whose renewal finds it gone no longer keeps a ref write out, so the verification stops before the next ref's
    cleanup: the ref reclaimed before stays reclaimed, the next says it was not, and the obligation stays open. The hold
    lasts 3 s here, so its keeper renews every second and notices the deleted row within one, with two seconds to spare
    for a renewal a loaded worker delays."""
    uri = str(tmp_path / "subjects")
    lance.write_dataset(rows("alice", "bob"), uri, data_storage_version="2.2", enable_stable_row_ids=True)
    lance.dataset(uri).create_branch("work")
    recorded = ref_heads(lance.dataset(uri))
    erasure_job(uri, PREDICATE).run()
    main_before = _versions(uri)["main"]
    table_uuid = "0b5d8a8c-2f6e-4d1a-9c3b-7e1f0a2d4c6b"
    seeding.put_table(postgres_database.url, table_uuid, name="lance_catalog$db$t", location=uri)
    monkeypatch.setattr(history_holds, "HOLD", timedelta(seconds=3))
    real_cleanup = lance.LanceDataset.cleanup_old_versions

    def _the_hold_lost_after_the_first_ref(ds: lance.LanceDataset, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — Lance's own signature
        cleaned = real_cleanup(ds, *args, **kwargs)
        seeding.end_history_holds(postgres_database.url, table_uuid)
        deadline = time.monotonic() + 20
        while not any(record.message == "history_hold_lost" for record in caplog.records):
            assert time.monotonic() < deadline, "the keeper never found its hold gone"
            time.sleep(0.05)
        return cleaned

    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _the_hold_lost_after_the_first_ref)

    report = verify(
        lance.dataset(uri),
        storage_options=StorageOptions(),
        reopen=lambda: lance.dataset(uri),
        table="t",
        predicate=PREDICATE,
        retention=timedelta(0),
        trusted=recorded,
        history=TableHistory(database=catalog_pool, table_uuid=table_uuid),
        derived=list,
    )

    outcomes = {s.surface: s.outcome for s in report.surfaces if s.surface.startswith("history:")}
    assert (outcomes, _versions(uri)["main"], report.settled) == ({"history:work": "reclaimed", "history:main": "failed"}, main_before, False)


def test_the_door_reads_the_store_the_table_lives_in_with_the_requests_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database) -> None:
    """Every hop the verification door takes to the store carries the request's storage options: the verification
    and its reopen. Without them an `s3://` table is read as a local path, and the reopen fails."""
    ns = lance_namespace.connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(lance_namespace.CreateNamespaceRequest(id=["db"], properties=with_minted_uuid(None)))
    create_table(
        ns,
        StorageOptions(),
        ["db", "subjects"],
        table=rows(SUBJECT),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="db$subjects",
    )
    so = StorageOptions(options={"aws_region": "eu-north-1"})
    seen: dict[str, Any] = {}

    def _record(dataset: Any, **kwargs: Any) -> ErasureReport:
        seen.update(kwargs)
        return ErasureReport(table="db$subjects", predicate=PREDICATE)

    monkeypatch.setattr(door.erasure, "verify", _record)
    application = erasure_doors(ns, catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control")))
    application.dependency_overrides[get_storage_options] = lambda: so
    with TestClient(application) as client:
        recorded = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": PREDICATE})
        assert recorded.status_code == 202, recorded.text
        response = client.post(f"/management/v1/table/db$subjects/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": PREDICATE})

    assert response.status_code == 200, response.text
    assert seen["storage_options"] == so
    assert _options_the_reopen_passes(seen["reopen"], monkeypatch) == [so.in_clear()]


def _options_the_reopen_passes(reopen: Callable[[], Any], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Call ``reopen`` and answer the ``storage_options`` each `lance.dataset` it made was handed."""
    opened: list[Any] = []
    real = lance.dataset
    signature = inspect.signature(real)

    def _dataset(*args: Any, **kwargs: Any) -> lance.LanceDataset:
        opened.append(signature.bind(*args, **kwargs).arguments.get("storage_options"))
        return real(*args, **kwargs)

    monkeypatch.setattr(lance, "dataset", _dataset)
    reopen()
    return opened
