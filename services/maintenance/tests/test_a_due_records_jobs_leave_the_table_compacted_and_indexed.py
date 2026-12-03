"""A table's due record lists Lance's own maintenance jobs, in the order that leaves nothing due once they have run.

The jobs are Lance's own maintenance skill's (pinned in ``skills-lock.json``, its ``references/operations.md``):
``{table, operation, options}``, an index update before a compaction, and after a compaction an update of each index a
compaction leaves behind. Each case runs the jobs in the listed order with the pylance calls a stock backend makes,
``optimize_indices`` and ``compact_files`` with the job's options, and then asks the due evaluation again.

Measured on pylance 15.0.0 (2026-12-03), on tables created as the catalog creates one (2.2, stable row ids): with 3,200
indexed rows in 32 fragments and 800 appended in 8, updating the indices first and then compacting leaves 1 fragment,
where compacting first leaves 2, since Lance merges only fragments the same index segments cover, and reaching 1 then
takes an index update and a second compaction (``lance_docs/lance/guide/indexing.md`` § Compaction and Rebuilding says
to compact first; the measurement and the skill say otherwise). An IVF_FLAT index whose appended rows went into a segment
of their own keeps the compaction at 2 fragments until its segments are merged. A compaction leaves a ZoneMap, a
BloomFilter and an Fm index uncovering every row it rewrote, while a BTree, an Inverted and an NGram index follow the rows.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import lance
import numpy as np
import pyarrow as pa
import pytest

from lakehouse.records.maintenance_due import CompactJob, MaintenanceJob, OptimizeIndicesJob
from lakehouse.storage.options import StorageOptions
from maintenance.services.due import DueQuestion, evaluate_due


TABLE = "acme$db$t"


def _rows(first: int, last: int) -> pa.Table:
    vectors = pa.FixedSizeListArray.from_arrays(pa.array(np.random.default_rng(first).random((last - first) * 8, dtype=np.float32)), 8)
    return pa.table({"id": pa.array(range(first, last), pa.int64()), "v": pa.array(range(first, last), pa.int64()), "vec": vectors})


def _created(uri: str, rows: pa.Table, *, max_rows_per_file: int) -> None:
    lance.write_dataset(rows, uri, max_rows_per_file=max_rows_per_file, data_storage_version="2.2", enable_stable_row_ids=True)


def _appended(uri: str, rows: pa.Table, *, max_rows_per_file: int) -> None:
    lance.write_dataset(rows, uri, mode="append", max_rows_per_file=max_rows_per_file)


def _scalar_indexed_then_appended(uri: str) -> None:
    """A BTree index, which follows rows through a compaction, and a ZoneMap, which a compaction leaves behind, over 32
    fragments, then 8 fragments neither covers."""
    _created(uri, _rows(0, 3200), max_rows_per_file=100)
    lance.dataset(uri).create_scalar_index("id", "BTREE", name="id_btree")
    lance.dataset(uri).create_scalar_index("v", "ZONEMAP", name="v_zonemap")
    _appended(uri, _rows(3200, 4000), max_rows_per_file=100)


def _vector_index_in_two_segments(uri: str) -> None:
    """An IVF_FLAT index whose plain update put the appended rows in a segment of their own."""
    _created(uri, _rows(0, 512), max_rows_per_file=64)
    lance.dataset(uri).create_index("vec", "IVF_FLAT", name="vec_ivf", num_partitions=2)
    _appended(uri, _rows(512, 576), max_rows_per_file=32)
    lance.dataset(uri).optimize.optimize_indices()


def _run(uri: str, jobs: list[MaintenanceJob]) -> None:
    """Each job, in order, as a stock backend runs it: Lance's own call with the job's options."""
    for job in jobs:
        dataset = lance.dataset(uri)
        match job:
            case CompactJob():
                dataset.optimize.compact_files(**job.options.model_dump(mode="json"))
            case OptimizeIndicesJob():
                dataset.optimize.optimize_indices(**job.options.model_dump(mode="json"))


@pytest.mark.parametrize(
    ("build", "listed"),
    [
        pytest.param(
            _scalar_indexed_then_appended,
            [
                {"table": TABLE, "operation": "optimize_indices", "options": {"index_names": ["id_btree", "v_zonemap"]}},
                {"table": TABLE, "operation": "compact", "options": {}},
                {"table": TABLE, "operation": "optimize_indices", "options": {"index_names": ["v_zonemap"]}},
            ],
            id="indices-first-and-the-zonemap-updated-after",
        ),
        pytest.param(
            _vector_index_in_two_segments,
            [
                {"table": TABLE, "operation": "optimize_indices", "options": {"index_names": ["vec_ivf"], "num_indices_to_merge": 2}},
                {"table": TABLE, "operation": "compact", "options": {}},
            ],
            id="segments-merged-before-the-compaction",
        ),
    ],
)
def test_the_jobs_run_in_their_order_leave_one_fragment_and_nothing_due(tmp_path: Path, build: Callable[[str], None], listed: list[dict[str, object]]) -> None:
    uri = str(tmp_path / "t.lance")
    build(uri)
    question = DueQuestion(table=TABLE, uuid=str(uuid4()), location=uri)

    record = evaluate_due(question, StorageOptions(), now=datetime.now(UTC))

    assert record is not None, "nothing was due on a table with unindexed rows in small fragments"
    assert [job.model_dump(mode="json") for job in record.jobs] == listed
    _run(uri, record.jobs)
    assert (len(lance.dataset(uri).get_fragments()), evaluate_due(question, StorageOptions(), now=datetime.now(UTC))) == (1, None)
