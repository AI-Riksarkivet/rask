"""The lineage coordinates written into a table's schema metadata at create, so a copied dataset can still be traced.

Never add the creator: the file lies on object storage, where anyone with access to the bucket reads it without a grant.
The creator is found in the catalog's provenance through the table's uuid (`lineage.dataset_id`).
"""

from typing import cast

import pyarrow as pa


#: `lineage.dataset_id` is not stamped here: `catalog.services.tables.creation` knows the table's uuid.
_KEY_NAMESPACE = "lineage.namespace"


def build_lineage_metadata(*, namespace: str) -> dict[str, str]:
    """The schema metadata to stamp at create; `namespace` is the dataset namespace the catalog's events name tables under."""
    return {_KEY_NAMESPACE: namespace}


def stamp_lineage_metadata(table: pa.Table, metadata: dict[str, str]) -> pa.Table:
    """`table` with `metadata` merged into its schema metadata, where `metadata` wins. The columns are not copied."""
    held = cast("dict[bytes, bytes] | None", table.schema.metadata)  # pyarrow ships no types
    stamped = {key.encode(): value.encode() for key, value in metadata.items()}
    return table.replace_schema_metadata((held or {}) | stamped)
