"""A table with no authorization tuple refuses everybody, its creator included, so the drift report names it."""

from lakehouse.maintenance_doors import GrantCensusResponse
from maintenance.services import reconcile


def test_only_a_table_with_no_tuples_is_reported() -> None:
    # OpenFGA names a table by its uuid, which the table's row holds.
    bare, held = "4e5f6a7b-8c9d-4e0f-9a1b-2c3d4e5f6a7b", "9d1c2b3a-4f5e-4a6b-8c7d-0e1f2a3b4c5d"
    silver = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    names = {"lakehouse$silver$features": bare, "lakehouse$silver$held": held}
    found = reconcile._ungoverned_tables(
        reconcile.Sources(
            tables=[(table, "s3://lakehouse-wh") for table in [*names, "lakehouse$silver$rowless"]],
            table_uuids=names,
            settled_tables={uuid: table for table, uuid in names.items()},
            namespaces_after={silver: "lakehouse$silver"},
            # The container still names the table, which is no tuple of the table's own.
            tuples=GrantCensusResponse(enabled=True, counts_by_type={"table": {held: 2}}, named_by={f"table:{bare}": [f"namespace:{silver}"]}),
        )
    )

    assert [(f.table, f.fga_object, f.container, f.missing) for f in found] == [
        ("lakehouse$silver$features", f"table:{bare}", f"namespace:{silver}", ["parent"]),
        ("lakehouse$silver$rowless", None, None, []),
    ]
