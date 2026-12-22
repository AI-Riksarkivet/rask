"""Opens a table by its name, for a test that arranges one or reads what a request left.

A catalog door never does this: it acts on the location its request resolved (`table_claims.DoorTable`). This open judges
no declared base.
"""

import lance
from lance_namespace import DescribeTableRequest, LanceNamespace, TableNotFoundError

from catalog.core.namespace import open_resolved_dataset_unchecked
from lakehouse.storage.options import StorageOptions


def open_by_name(
    ns: LanceNamespace, storage_options: StorageOptions, table_id: list[str], *, version: int | None = None, branch: str | None = None
) -> lance.LanceDataset:
    """Open the ref named at the location `table_id` describes to now.

    Raises:
        TableNotFoundError: The name describes to no location.
    """
    described = ns.describe_table(DescribeTableRequest(id=list(table_id)))
    if not described.location:
        raise TableNotFoundError(f"table {table_id} describes to no location")
    return open_resolved_dataset_unchecked(str(described.location), storage_options, table_id, version=version, branch=branch)
