"""The `LANCE_LOG` the chart gives the catalog keeps Lance's event lines on stderr and prints no row's value there.

Lance's `lance::error` logger quotes the message of the call that failed, and a failed cast quotes the value it could not
cast. pylance reads `LANCE_LOG` once, at its import, so the refused call runs in a process of its own.
"""

import os
import subprocess
import sys
from typing import Final

from tests.chart.chart_render import DEFAULT_ARGS, containers, env_of, render


_ROWS_VALUE: Final = "19800101-1234"

#: Analyzes a plan whose filter casts a text column to a number, and prints the refusal's class.
_REFUSED_CAST: Final = f"""
import io, tempfile
import pyarrow as pa
from lance_namespace import AnalyzeTableQueryPlanRequest, CreateTableRequest, connect

ns = connect("dir", {{"root": tempfile.mkdtemp()}})
vectors = pa.array([[0.0, 1.0], [1.0, 0.0]], pa.list_(pa.float32(), 2))
table = pa.table({{"id": [1, 2], "s": ["{_ROWS_VALUE}", "7"], "v": vectors}})
stream = io.BytesIO()
with pa.ipc.new_stream(stream, table.schema) as writer:
    writer.write_table(table)
ns.create_table(CreateTableRequest(id=["t"]), stream.getvalue())
asked = {{"id": ["t"], "filter": "cast(s as bigint) > 1", "k": 1, "vector": {{"single_vector": [0.0, 1.0]}}, "vector_column": "v"}}
try:
    ns.analyze_table_query_plan(AnalyzeTableQueryPlanRequest.from_dict(asked))
except Exception as refused:
    print("{_ROWS_VALUE}" in str(refused))
"""


def test_a_refused_cast_leaves_the_rows_value_out_of_the_catalogs_log_and_keeps_lances_events(tmp_path) -> None:
    (rendered,) = {env_of(container).get("LANCE_LOG", "") for _, name, container in containers(render(*DEFAULT_ARGS)) if name == "catalog"}

    ran = subprocess.run(
        [sys.executable, "-c", _REFUSED_CAST],
        env={**os.environ, "LANCE_LOG": rendered, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    # The refusal itself quotes the value, so the log had it to print.
    assert ran.stdout == "True\n"
    assert _ROWS_VALUE not in ran.stderr
    assert "lance::events" in ran.stderr
