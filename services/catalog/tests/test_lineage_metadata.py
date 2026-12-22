"""The lineage coordinates a create stamps into the Arrow schema metadata."""

import pyarrow as pa

from catalog.core.lineage_metadata import build_lineage_metadata, stamp_lineage_metadata


def _schema_meta(table: pa.Table) -> dict[str, str]:
    return {k.decode(): v.decode() for k, v in (table.schema.metadata or {}).items()}


def test_stamp_preserves_existing_schema_metadata() -> None:
    schema = pa.schema([("id", pa.int64())], metadata={"existing": "keep"})
    table = pa.table({"id": [1]}, schema=schema)
    meta = _schema_meta(stamp_lineage_metadata(table, build_lineage_metadata(namespace="a$b")))
    assert meta["existing"] == "keep"
    assert meta["lineage.namespace"] == "a$b"
