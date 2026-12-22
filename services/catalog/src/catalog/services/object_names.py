"""Finds the current names of the tables and namespaces that grants name by uuid.

The names are for display only, and no decision may read them: an object whose name cannot be read is left unnamed and
logged.
"""

import logging
from collections.abc import Iterable
from functools import partial

from lance_namespace import InternalError, LanceNamespaceError, ServiceUnavailableError

from catalog.core.config import CatalogStore, shared_lance_session
from catalog.core.identifiers import is_spelled_as_a_uuid
from catalog.services import manifest_reclaim
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.records import namespace_index, table_rows
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def current_names(settings: CatalogStore, database: Database, objects: Iterable[str], *, roots: list[str]) -> dict[str, str]:
    """The name of each `table:<uuid>` and `namespace:<uuid>` in `objects`, keyed by the object. Blocking.

    Anything else, and an object that is gone, in the trash or unreadable, is left out.
    """
    asked = list(objects)
    tables = {ident for obj in asked if (ident := _uuid_of("table", obj)) is not None}
    namespaces = {ident for obj in asked if (ident := _uuid_of("namespace", obj)) is not None}
    named = _table_names(database, tables) if tables else {}
    if namespaces:
        recorded = {uuid: name for root in roots for uuid, name in _recorded(root, settings.storage_options()).items()}
        named |= {fga_ids.namespace_object(uuid): recorded[uuid] for uuid in namespaces if uuid in recorded}
    return named


def _table_names(database: Database, tables: set[str]) -> dict[str, str]:
    """The names of `tables` that are not in the trash. Empty when the database does not answer."""
    try:
        held = database.read_blocking(partial(table_rows.of_uuids, table_uuids=tables))
    except LanceNamespaceError as exc:
        log.warning("object_name_rows_unread", extra={"error": f"{type(exc).__name__}: {exc}"})
        return {}
    return {fga_ids.table_object(uuid): row.name for uuid, row in held.items() if not row.dropped}


async def index_roots(database: Database, settings: CatalogStore) -> list[str]:
    """The roots `current_names` looks for namespaces under. Empty when the database does not answer."""
    try:
        return await manifest_reclaim.roots(database, settings)
    except (ServiceUnavailableError, InternalError) as exc:
        log.warning("object_name_roots_unread", extra={"error": f"{type(exc).__name__}: {exc}"})
        return []


def _uuid_of(kind: str, obj: str) -> str | None:
    typed, _, ident = obj.partition(":")
    return ident if typed == kind and is_spelled_as_a_uuid(ident) else None


def _recorded(root: str, storage_options: StorageOptions) -> dict[str, str]:
    """The names of the namespaces under `root`, by uuid. Empty when its index is missing or cannot be read."""
    try:
        return namespace_index.recorded_namespaces([root], storage_options, session=shared_lance_session()).by_uuid
    except (OSError, ValueError, RuntimeError) as exc:
        log.warning("object_name_index_unread", extra={"root": root, "error": f"{type(exc).__name__}: {exc}"})
        return {}
