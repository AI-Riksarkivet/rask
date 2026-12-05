"""Which indices an optimize is due on: the index half of a table's due record (ADR 0162).

Maintenance optimizes no index; it names the indices a bring-your-own job should optimize. An index is due when it
leaves rows unindexed — queries touching them fall back to a flat scan — or carries more segments than a query should
fan out over. Both are read off the manifest (``describe_indices()``'s segments and the fragments' recorded rows), which
on pylance 13.0.0 answer what ``stats.index_stats`` does without reading the index's files ([[LH-575]]).
"""

from datetime import UTC, datetime
from pathlib import Path

import lance
import numpy as np
import pyarrow as pa
import pytest
from pydantic import SecretStr
from tests.postgres_server import PostgresDatabase

from lakehouse.database import Database
from lakehouse.records.maintenance_due import IndexDue
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services.due import DueQuestion, evaluate_due, refresh_due
from maintenance.services.index_health import user_indices
from tests import seeding


def _indexed(tmp_path: Path, *, rows: int = 200) -> str:
    """A dataset with a scalar index over every row."""
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"id": pa.array(range(rows), pa.int64())}), uri)
    lance.dataset(uri).create_scalar_index("id", index_type="BTREE", name="id_btree")
    return uri


def test_rows_deleted_from_an_unindexed_fragment_are_not_left_unindexed(tmp_path: Path) -> None:
    """A fragment's live rows are its physical rows less those its deletion file records, as ``stats.index_stats`` counts
    them: the test asks it as the oracle, which maintenance never does."""
    uri = _indexed(tmp_path)
    lance.write_dataset(pa.table({"id": pa.array(range(200, 260), pa.int64())}), uri, mode="append")
    lance.dataset(uri).delete("id >= 250")
    ds = lance.dataset(uri)

    read = user_indices(ds)

    assert (read, ds.stats.index_stats("id_btree")["num_unindexed_rows"]) == (
        [IndexDue(name="id_btree", index_type="BTree", unindexed_rows=50, segments=1)],
        50,
    )


def _vectors(rows: int, *, seed: int) -> pa.FixedSizeListArray:
    return pa.FixedSizeListArray.from_arrays(pa.array(np.random.default_rng(seed).random(rows * 8, dtype=np.float32)), 8)


def test_a_vector_index_a_plain_optimize_only_appends_to_is_due_naming_the_merge(tmp_path: Path) -> None:
    """[[LH-562]], measured on pylance 15.0.0 (2026-12-03): ``optimize_indices()``, the call ``lance_docs`` tells a writer
    to make after an append, covers the new rows of an IVF_FLAT index with one more segment each round, so after five
    rounds it holds six and stays due until its optimize merges them, with no compaction due; the record's job names that
    merge in Lance's own parameter, and ``num_indices_to_merge=6`` leaves one segment."""
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"v": _vectors(512, seed=0)}), uri)
    lance.dataset(uri).create_index("v", "IVF_FLAT", name="v_ivf", num_partitions=4)
    for round_ in range(1, 6):
        lance.write_dataset(pa.table({"v": _vectors(64, seed=round_)}), uri, mode="append")
        lance.dataset(uri).optimize.optimize_indices()

    question = DueQuestion(table="db$t", uuid="5c1f9e3a-7b2d-4e6f-8a0c-1d3b5e7f9a2c", location=uri, compact_enabled=False)
    record = evaluate_due(question, StorageOptions(), now=datetime.now(UTC))

    assert record is not None and [job.model_dump(mode="json") for job in record.jobs] == [
        {"table": "db$t", "operation": "optimize_indices", "options": {"index_names": ["v_ivf"], "num_indices_to_merge": 6}}
    ]


def test_an_index_whose_describe_fails_decides_nothing_and_its_due_record_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """A describe the store did not answer says nothing about the index: the table's due record keeps it, and the pass
    reads it again, where reading the failure as "no index due" deleted the record."""
    uri = _indexed(tmp_path)
    lance.write_dataset(pa.table({"id": pa.array(range(200, 260), pa.int64())}), uri, mode="append")
    settings = MaintenanceSettings(s3_bucket="lance-catalog", s3_secret_access_key=SecretStr("unit"), control_root=f"file://{tmp_path / 'control'}")
    question = DueQuestion(table="db$t", uuid="5c1f9e3a-7b2d-4e6f-8a0c-1d3b5e7f9a2c", location=uri, compact_enabled=False)
    seeding.put_table(catalog_database.url, question.uuid, name=question.table, location=uri)
    assert refresh_due(question, settings, database=maintenance_database, now=datetime.now(UTC)) == "due"

    def unanswered(_ds: lance.LanceDataset) -> list[object]:
        raise OSError("the store did not answer")

    monkeypatch.setattr(lance.LanceDataset, "describe_indices", unanswered)
    verdict = refresh_due(question, settings, database=maintenance_database, now=datetime.now(UTC))

    kept = seeding.read_due(catalog_database.url, question.uuid)
    assert (verdict, kept.indices if kept is not None else None) == ("failed", [IndexDue(name="id_btree", index_type="BTree", unindexed_rows=60, segments=1)])
