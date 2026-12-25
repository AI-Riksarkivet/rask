"""A level is asked once for each rung, so a refusal's cost follows a table's depth and does not multiply with it."""

import asyncio
import json
import pathlib
import time
from typing import Any

from lakehouse.governed import fga_provision, fga_reads


_RELATIONS = ("can_get_metadata", "can_read_data", "can_write_data", "can_drop", "can_maintain", "can_create_tag", "can_classify")
_TABLES = ("table:1", "table:2", "table:3")


def _reads_by_question(log_dir: pathlib.Path, *, questions: int) -> dict[tuple[str, str], int]:
    """The datastore reads of each `(relation, object)` checked, once OpenFGA has logged `questions` of them."""
    deadline = time.monotonic() + 30
    while True:
        # The last line may be half written.
        lines = "".join(log.read_text() for log in log_dir.glob("openfga-*.log")).split("\n")[:-1]
        entries = [json.loads(line) for line in lines if '"datastore_query_count"' in line and '"tuple_key"' in line]
        asked = [(entry["raw_request"]["tuple_key"], entry["datastore_query_count"]) for entry in entries]
        reads = {(key["relation"], key["object"]): count for key, count in asked}
        if len(reads) == questions:
            return reads
        assert time.monotonic() < deadline, f"OpenFGA logged {len(reads)} of {questions} checks within 30 s"
        time.sleep(0.01)


def test_each_level_a_table_lies_deeper_adds_the_same_reads_to_a_refusal(openfga_logging_requests: Any, tmp_path: pathlib.Path) -> None:
    store = openfga_logging_requests
    store.write(
        ("project:p", "project", "warehouse:w"),
        ("warehouse:w", "parent", "namespace:1"),
        ("namespace:1", "parent", "namespace:2"),
        ("namespace:2", "parent", "namespace:3"),
        *[(f"namespace:{table.removeprefix('table:')}", "parent", table) for table in _TABLES],
    )

    async def ask() -> list[bool]:
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client:
            return [await fga_reads.check(client, user="dex~stranger", relation=relation, obj=table) for relation in _RELATIONS for table in _TABLES]

    # An allowed check stops at the first grant it finds; a refused one looks everywhere, so its count is the same each time.
    assert not any(asyncio.run(ask()))
    reads = _reads_by_question(tmp_path, questions=len(_RELATIONS) * len(_TABLES))
    costs = {relation: [reads[relation, table] for table in _TABLES] for relation in _RELATIONS}

    uneven = {relation: cost for relation, cost in costs.items() if not 0 < cost[1] - cost[0] == cost[2] - cost[1]}
    assert uneven == {}, "reads to refuse under one, two and three namespaces"
