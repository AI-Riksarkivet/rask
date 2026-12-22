"""A table with no authorization tuple refuses everybody, its creator included, so the drift report names it."""

from maintenance.services import reconcile


def test_only_a_table_with_no_tuples_is_reported() -> None:
    # OpenFGA names a table by its uuid, which the table's row holds.
    bare, held = "4e5f6a7b-8c9d-4e0f-9a1b-2c3d4e5f6a7b", "9d1c2b3a-4f5e-4a6b-8c7d-0e1f2a3b4c5d"
    found = reconcile._ungoverned_tables(
        [("lakehouse$silver$features", "s3://lakehouse-wh"), ("lakehouse$silver$held", "s3://lakehouse-wh")],
        uuids={"lakehouse$silver$features": bare, "lakehouse$silver$held": held},
        governed={held: 2},
    )

    assert [(f.table, f.root) for f in found] == [("lakehouse$silver$features", "s3://lakehouse-wh")]
