"""The name a table or namespace holds now, read off the uuid object its grants are held by ([[LH-591]]).

A grant names ``table:<uuid>`` or ``namespace:<uuid>`` (ADR 0173 §8), so a surface listing grants names the object as its
callers address it only by asking the catalog which name holds that uuid now. A table's is the name its row in the
catalog's database is held under, which a rename moves; a namespace's is the ``object_id`` of the root's ``__manifest`` row
carrying its ``rask.uuid`` in its JSON ``metadata`` (``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table
Schema).

A name is a label beside the uuid, never what a decision reads, so an index or a database that cannot be read leaves its
objects unnamed and is logged at WARNING, rather than failing the answer that lists them. Every function is BLOCKING IO;
callers threadpool it.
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
    """The name each ``table:<uuid>`` and ``namespace:<uuid>`` in ``objects`` holds now, keyed by the object.

    An object of any other type, one whose id is not a uuid, and one nothing names now (gone, trashed, or unread) is
    absent from the answer.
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
    """The name each table in ``tables`` holds: the one its row is held under, while the table is not in the trash. One
    read of the catalog's database; none named while it does not answer."""
    try:
        held = database.read_blocking(partial(table_rows.of_uuids, table_uuids=tables))
    except LanceNamespaceError as exc:
        log.warning("object_name_rows_unread", extra={"error": f"{type(exc).__name__}: {exc}"})
        return {}
    return {fga_ids.table_object(uuid): row.name for uuid, row in held.items() if not row.dropped}


async def index_roots(database: Database, settings: CatalogStore) -> list[str]:
    """Every root an index can be at (:func:`manifest_reclaim.roots`) for :func:`current_names`; none while the catalog's
    database does not answer, since a name shown beside an object is best effort."""
    try:
        return await manifest_reclaim.roots(database, settings)
    except (ServiceUnavailableError, InternalError) as exc:
        log.warning("object_name_roots_unread", extra={"error": f"{type(exc).__name__}: {exc}"})
        return []


def _uuid_of(kind: str, obj: str) -> str | None:
    typed, _, ident = obj.partition(":")
    return ident if typed == kind and is_spelled_as_a_uuid(ident) else None


def _recorded(root: str, storage_options: StorageOptions) -> dict[str, str]:
    """The name each namespace ``root``'s index records holds, by its uuid; none for a root holding no index or one that
    cannot be read."""
    try:
        return namespace_index.recorded_namespaces([root], storage_options, session=shared_lance_session()).by_uuid
    except (OSError, ValueError, RuntimeError) as exc:
        log.warning("object_name_index_unread", extra={"root": root, "error": f"{type(exc).__name__}: {exc}"})
        return {}
