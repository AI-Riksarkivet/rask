"""The table a catalog door hands its handler, built without a request for a test that drives the handler's service."""

import uuid
from typing import Final

from lance_namespace import LanceNamespace

from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.services.table_claims import DoorTable, ResolvedTable, TableClaims, commit_filer, resolve
from lakehouse.database import Database
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records.base_registry import BaseRegistry
from lakehouse.records.control_root import ControlRoot
from tests import seeding


#: The Arrow body cap a write door's handler is handed: the catalog's own default, read off its setting.
BODY_LIMIT: Final[int] = Settings.model_fields["max_body_bytes"].default


def record_judge(store: ControlRoot) -> BaseJudge:
    """The judge a door asks of a declared base, over the base records the catalog keeps on the control root ``store``
    names."""
    return BaseJudge(registry=BaseRegistry(control_root=store.control_root, storage_options=store.storage_options), configured=[])


def door_table(ns: LanceNamespace, store: ControlRoot, segments: list[str], *, database: Database) -> DoorTable:
    """The table ``segments`` names now, whose commits judge the contract the catalog's ``database`` holds for it
    (`catalog_pool`)."""
    claims = judged(store, database)
    return DoorTable(
        ns,
        claims,
        resolve(ns, database, segments),
        judge=record_judge(store),
        file_commit=commit_filer(store),
        database=database,
    )


def judged(store: ControlRoot, database: Database) -> TableClaims:
    """The control root ``store`` names, with the catalog's ``database`` a door reads its table's row from."""
    return TableClaims(control_root=store.control_root, storage_options=store.storage_options, database=database)


def judged_at(registry: BaseRegistry, database: Database) -> TableClaims:
    """:func:`judged` for the control root the base records of ``registry`` are kept on."""
    return TableClaims(control_root=registry.control_root, storage_options=registry.storage_options, database=database)


def held_and_resolved(ns: LanceNamespace, database: Database, database_url: str, segments: list[str]) -> ResolvedTable:
    """The table ``segments`` names, resolved as a door resolves it, for a table written straight to ``ns``: its row is
    put in the catalog's database at ``database_url`` first where none holds its location, as its create leaves one."""
    resolved = resolve(ns, database, segments)
    if resolved.location is None or resolved.claim is not None:
        return resolved
    seeding.put_table(database_url, str(uuid.uuid4()), name=CATALOG_DELIMITER.join(segments), location=resolved.location)
    return resolve(ns, database, segments)
