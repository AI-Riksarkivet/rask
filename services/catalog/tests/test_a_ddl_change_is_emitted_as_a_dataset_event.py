"""A catalog DDL change goes on the wire as a `DatasetEvent`; a data write stays a `RunEvent`.

A run event for a schema change would claim a run and a job that never executed.
"""

from typing import Any

import pytest

from catalog.core.lineage_emit import InputRef, build_write_event


DDL_OPERATIONS = (
    "create_table",
    "drop_index",
)


def _event(operation: str, inputs: list[InputRef] | None = None) -> dict[str, Any]:
    return build_write_event(
        table_id="alpha$bronze$images",
        namespace="alpha$bronze",
        author="alice",
        version=1,
        operation=operation,
        run_id="r1",
        event_time="2026-09-23T00:00:00+00:00",
        job_namespace="lance-catalog",
        project="acme",
        inputs=inputs,
    )


@pytest.mark.parametrize("operation", DDL_OPERATIONS)
def test_every_ddl_operation_is_emitted_as_a_dataset_event(operation: str) -> None:
    event = _event(operation)
    assert "dataset" in event, f"{operation} is emitted as a run's event, which mints a job nobody ran"
    assert "run" not in event and "job" not in event, f"{operation} carries members the spec forbids on a DatasetEvent"
    assert "eventType" not in event, f"{operation} carries an eventType, which a DatasetEvent does not define"


def test_a_ddl_change_that_derived_the_table_keeps_its_run() -> None:
    """A `DatasetEvent` has no `inputs`, so a create that names one would lose the link to its source."""
    event = _event("create_table", inputs=[InputRef(name="alpha$bronze$old", version=3)])
    assert "run" in event and "job" in event, "a derived create lost the run that carries its source"
    assert [(i["namespace"], i["name"], i["facets"]["version"]["datasetVersion"]) for i in event["inputs"]] == [("alpha$bronze", "alpha$bronze$old", "3")]
