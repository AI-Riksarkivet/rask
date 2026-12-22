"""A catalog write says what it did to a table in OpenLineage's own `lifecycleStateChange` facet, for any OpenLineage reader."""

import pytest

from lakehouse.events.openlineage import (
    lifecycle_facet,
)


@pytest.mark.parametrize(
    "operation",
    ["compaction"],
)
def test_a_data_operation_claims_no_lifecycle_change(operation: str) -> None:
    """The enum has no value for a change of rows, and `OVERWRITE` would tell a reader the table was replaced."""
    assert lifecycle_facet("p", operation) is None


@pytest.mark.parametrize(
    ("operation", "change"),
    [
        ("create_table", "CREATE"),
        ("declare_table", "CREATE"),
        ("register_table", "CREATE"),
        ("drop_table", "DROP"),
        ("deregister_table", "DROP"),
        ("add_columns", "ALTER"),
        ("alter_columns", "ALTER"),
        ("drop_columns", "ALTER"),
        ("create_index", "ALTER"),
        ("drop_index", "ALTER"),
        ("update_schema_metadata", "ALTER"),
        ("rename_table", "RENAME"),
        ("overwrite_table", "OVERWRITE"),
    ],
)
def test_each_ddl_operation_says_the_change_it_made(operation: str, change: str) -> None:
    facet = lifecycle_facet("p", operation, renamed_from=("lance://estate", "db$old") if operation == "rename_table" else None)

    assert facet is not None
    assert facet.lifecycle_state_change == change
