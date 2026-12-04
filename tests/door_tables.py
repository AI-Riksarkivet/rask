"""The table a catalog door hands its handler, built without a request for a test that drives the handler's service."""

from typing import Final

from lance_namespace import LanceNamespace

from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.services.table_claims import DoorTable, TableClaims, commit_filer, resolve
from lakehouse.database import Database
from lakehouse.records.base_registry import BaseRegistry
from lakehouse.records.location_claims import ClaimStore


#: The Arrow body cap a write door's handler is handed: the catalog's own default, read off its setting.
BODY_LIMIT: Final[int] = Settings.model_fields["max_body_bytes"].default


def record_judge(store: ClaimStore) -> BaseJudge:
    """The judge a door asks of a declared base, over the base records the catalog keeps on the control root beside the
    claims ``store`` holds."""
    return BaseJudge(registry=BaseRegistry(control_root=store.control_root, storage_options=store.storage_options), configured=[])


def door_table(ns: LanceNamespace, store: ClaimStore, segments: list[str], *, database: Database) -> DoorTable:
    """The table ``segments`` names now, whose commits judge the contract the catalog's ``database`` holds for it
    (`catalog_pool`)."""
    claims = judged(store, database)
    return DoorTable(
        ns,
        claims,
        resolve(ns, claims, segments),
        judge=record_judge(store),
        file_commit=commit_filer(store),
        database=database,
    )


def judged(store: ClaimStore, database: Database) -> TableClaims:
    """The claims ``store`` holds as a door takes, fences and hands them over: judged against the trash ``database``
    keeps."""
    return TableClaims(control_root=store.control_root, storage_options=store.storage_options, database=database)


def judged_at(registry: BaseRegistry, database: Database) -> TableClaims:
    """:func:`judged` for the claims kept beside the base records of ``registry``."""
    return TableClaims(control_root=registry.control_root, storage_options=registry.storage_options, database=database)
