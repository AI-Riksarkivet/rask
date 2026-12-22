"""The table uuid a table's own schema metadata declares."""

from typing import Final

import pyarrow as pa


#: Any writer with the store's credential can set this to another value, so never identify a table by it.
LINEAGE_DATASET_ID_KEY: Final = "lineage.dataset_id"


def declare_dataset_id(table: pa.Table, dataset_id: str | None) -> pa.Table:
    """`table` declaring `dataset_id`, or with an inherited declaration removed when `dataset_id` is empty.

    Schema metadata survives column operations, so a table derived from another would otherwise carry its parent's id. The
    other metadata is kept.
    """
    metadata = dict(table.schema.metadata or {})
    key = LINEAGE_DATASET_ID_KEY.encode()
    if dataset_id:
        metadata[key] = dataset_id.encode()
    elif key not in metadata:
        return table
    else:
        del metadata[key]
    return table.replace_schema_metadata(metadata)
