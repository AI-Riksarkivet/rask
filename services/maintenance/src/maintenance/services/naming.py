"""Names a dataset by the table the catalog's `__manifest` records at its location.

A location ends in the table's uuid, so it holds no name. A producer's own `lineage.dataset_id` stamp is an unchecked claim
and is never used.
"""

import json
import logging
from collections.abc import Mapping
from functools import partial

from pydantic import BaseModel, Field

from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.lancekit.base_refs import key_uri, normalise, store_of
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.naming import CATALOG_DELIMITER, uuid_of
from lakehouse.records import table_rows
from lakehouse.records.table_rows import TableRow


log = logging.getLogger(__name__)


def row_at(database: Database, location: str) -> TableRow | None:
    """The row of the live or trashed table holding `location`. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(table_rows.at_path, location=location))


def claimed_location(control_root: str, row: TableRow) -> str:
    """The URI of a row's table. The row keeps only the decoded key; the store is the control root's."""
    return key_uri(store_of(control_root), row.path)


class TableIds(BaseModel):
    """The catalog's table ids by location, read off the `__manifest` of the roots asked about."""

    #: Normalised absolute location to the table's `object_id`.
    by_location: dict[str, str] = Field(default_factory=dict)
    #: A namespace's `object_id` to its uuid.
    namespace_uuids: dict[str, str] = Field(default_factory=dict)
    #: A table's `object_id` to its uuid, filled by `table_uuid` as each is asked for.
    table_uuids: dict[str, str] = Field(default_factory=dict)
    #: False when a root's manifest could not be read: a table missing from `by_location` may then still exist.
    complete: bool = True

    def of(self, location: str) -> str | None:
        return self.by_location.get(normalise(location))

    def location_of(self, table: str) -> str | None:
        """The normalised location recorded for `table`, or `None`."""
        return next((location for location, named in self.by_location.items() if named == table), None)

    def table_of(self, dataset: str) -> str | None:
        """The table recorded at `dataset`, or the one it is a branch of (`<table>/tree/<branch>`).

        Every `tree` segment is tried, since a branch's name or a registered table's location may hold one too.
        """
        segments = normalise(dataset).split("/")
        held = (self.by_location.get("/".join(segments[:end])) for end, segment in enumerate(segments) if segment == BRANCH_CONTAINER)
        return self.of(dataset) or next((table for table in held if table is not None), None)


def manifest_uuid(row: Mapping[str, object]) -> str | None:
    """The uuid in a namespace row's JSON `metadata`, or `None` when it holds none or does not parse."""
    metadata = row.get("metadata")
    if not isinstance(metadata, str):
        return None
    try:
        return uuid_of(json.loads(metadata))
    except ValueError:
        return None


class PolicyOwners(BaseModel):
    """The objects whose maintenance policy may govern one table: the table, then its namespaces."""

    table_uuid: str
    #: Outermost first. The warehouse, a name's first segment, is not among them: no policy is kept on it.
    namespace_uuids: list[str]


def table_uuid(names: TableIds, table: str, *, database: Database) -> str | None:
    """The uuid of `table`, or `None` when no row at its location names it. Blocking; cached on `names`.

    A row holding the location under another name is another table's, so it does not count. A database failure raises.
    """
    if table in names.table_uuids:
        return names.table_uuids[table]
    location = names.location_of(table)
    found = row_at(database, location) if location is not None else None
    if found is None or found.name != table:
        return None
    names.table_uuids[table] = found.uuid
    return found.uuid


def read_uuids(names: TableIds, table: str, *, database: Database) -> DatasetUuids:
    """The uuids of `table` and its namespace, for the events that name it. One that cannot be read is `None`."""
    namespace = fga_ids.parent_namespace_id(table)
    namespace_uuid = names.namespace_uuids.get(namespace) if namespace else None
    try:
        uuid = table_uuid(names, table, database=database)
    except Exception as exc:  # noqa: BLE001 - an unread row costs the event its uuid, never the event
        log.warning("maintenance_table_uuid_unread", extra={"table": table, "error": f"{type(exc).__name__}: {exc}"})
        uuid = None
    return DatasetUuids(table_uuid=uuid, namespace_uuid=namespace_uuid)


def policy_owners(names: TableIds, table: str, *, database: Database) -> PolicyOwners | None:
    """The uuids a maintenance policy for `table` is kept under, or `None` when any of them cannot be read.

    On `None` the caller must skip the table, never fall back to the default policy: the policy it could not find may be
    a legal hold (`cleanup_enabled=False`), and expiring without it would delete history its owner kept.
    """
    try:
        uuid = table_uuid(names, table, database=database)
    except Exception as exc:  # noqa: BLE001 - an unread row skips the table this pass
        log.warning("maintenance_table_uuid_unread", extra={"table": table, "error": f"{type(exc).__name__}: {exc}"})
        return None
    if uuid is None:
        return None
    segments = table.split(CATALOG_DELIMITER)
    ancestors = [fga_ids.canonical_object_id(segments[:depth]) for depth in range(2, len(segments))]
    unnamed = [ancestor for ancestor in ancestors if ancestor not in names.namespace_uuids]
    if unnamed:
        log.warning("maintenance_namespace_uuid_unread", extra={"table": table, "namespaces": unnamed})
        return None
    return PolicyOwners(table_uuid=uuid, namespace_uuids=[names.namespace_uuids[ancestor] for ancestor in ancestors])
