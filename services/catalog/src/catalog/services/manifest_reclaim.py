"""Removes old versions of `__manifest`, the Lance table in which the `dir` backend lists a root's namespaces and tables.

Every namespace operation writes the whole table again as a new version, and the backend never removes one (it commits with
`skip_auto_cleanup`, as read in Lance 13.0.0). A dropped name stays readable in the old versions until they are removed.
The retention must be longer than `connection_max_age_seconds`, since an open connection still reads its older version.
"""

import logging
from datetime import timedelta
from typing import Final

from pydantic import BaseModel

from catalog.core.config import CatalogStore, shared_lance_session
from lakehouse.database import Database
from lakehouse.records import control_prefixes, namespace_index
from lakehouse.records.warehouse_records import standing_warehouses
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

MANIFEST_TABLE: Final = control_prefixes.NAMESPACE_INDEX


class RootReclaim(BaseModel):
    """What one root's reclaim removed and kept."""

    root: str
    versions_removed: int
    bytes_removed: int
    versions_kept: int


async def roots(database: Database, settings: CatalogStore) -> list[str]:
    """Every root an index can be at: the catalog's own, and every warehouse's.

    Deactivated warehouses are included, because the names dropped from them would otherwise stay readable.
    """
    async with database.reading() as session:
        records = await standing_warehouses(session)
    found = [settings.root, *(record.root_uri for record in records)]
    return list(dict.fromkeys(root.rstrip("/") for root in found))


def reclaim(root: str, storage_options: StorageOptions, *, older_than: timedelta) -> RootReclaim | None:
    """Remove the versions of `root`'s index older than `older_than`. `None` when the root holds no index. Blocking.

    Raises:
        OSError: The store did not answer.
        ValueError: Lance refused the open or the cleanup.
        RuntimeError: Lance failed otherwise.
    """
    if (index := namespace_index.open_index(root, storage_options, session=shared_lance_session())) is None:
        return None
    with stored_objects.recording_removed_transactions(f"{root}/{MANIFEST_TABLE}", storage_options):
        stats = index.cleanup_old_versions(older_than=older_than, error_if_tagged_old_versions=False)
    return RootReclaim(root=root, versions_removed=stats.old_versions, bytes_removed=stats.bytes_removed, versions_kept=len(index.versions()))
