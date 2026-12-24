"""Maintenance optimizes no index. It lists the ones that a user's own job should optimize.

An index is due when it leaves rows out, which a query must then scan, or when it holds too many segments.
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
    """Maintenance counts from the manifest, without opening the index. Lance's own `index_stats` gives the right answer
    here."""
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


@pytest.mark.parametrize(
    ("index_type", "indexed", "optimized", "appended", "due"),
    [
        pytest.param("IVF_FLAT", 512, [64] * 5, 0, {"index_names": ["v_ivf"], "num_indices_to_merge": 6}, id="six-segments"),
        pytest.param("IVF_PQ", 0, [255], 0, None, id="too-few-rows-to-train"),
        pytest.param("IVF_PQ", 0, [255], 1, {"index_names": ["v_ivf"]}, id="enough-rows-to-train"),
    ],
)
def test_a_vector_index_is_due_only_the_optimize_that_clears_it(
    tmp_path: Path, index_type: str, indexed: int, optimized: list[int], appended: int, due: dict[str, object] | None
) -> None:
    """Each plain `optimize_indices()` after an append gives a vector index one more segment (pylance 15.0.0). The listed job
    names the parameter that merges them, or a user who runs it would leave the index due. No optimize clears a PQ index
    with too few rows to train it, so listing one would have a job commit an empty version at every run."""
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"v": _vectors(indexed, seed=0)}), uri)
    lance.dataset(uri).create_index("v", index_type, name="v_ivf", num_partitions=4, num_sub_vectors=2)
    for seed, rows in enumerate(optimized, start=1):
        lance.write_dataset(pa.table({"v": _vectors(rows, seed=seed)}), uri, mode="append")
        lance.dataset(uri).optimize.optimize_indices()
    if appended:
        lance.write_dataset(pa.table({"v": _vectors(appended, seed=99)}), uri, mode="append")

    question = DueQuestion(table="db$t", uuid="5c1f9e3a-7b2d-4e6f-8a0c-1d3b5e7f9a2c", location=uri, compact_enabled=False)
    record = evaluate_due(question, StorageOptions(), now=datetime.now(UTC))

    jobs = [job.model_dump(mode="json") for job in record.jobs] if record is not None else []
    assert jobs == ([] if due is None else [{"table": "db$t", "operation": "optimize_indices", "options": due}])


def test_an_index_whose_describe_fails_decides_nothing_and_its_due_record_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """A store that did not answer says nothing about the index, so it must not read as "no index is due"."""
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
