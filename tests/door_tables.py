"""The table a catalog door hands its handler, built without a request for a test that drives the handler's service."""

from collections.abc import Callable
from typing import Final

from lance_namespace import LanceNamespace

from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.services.table_claims import DoorTable, commit_filer, resolve
from lakehouse.database import Database
from lakehouse.records.base_registry import BaseRegistry
from lakehouse.records.location_claims import ClaimStore


#: The Arrow body cap a write door's handler is handed: the catalog's own default, read off its setting.
BODY_LIMIT: Final[int] = Settings.model_fields["max_body_bytes"].default


def record_judge(store: ClaimStore) -> BaseJudge:
    """The judge a door asks of a declared base, over the base records the catalog keeps on the control root beside the
    claims ``store`` holds."""
    return BaseJudge(registry=BaseRegistry(control_root=store.control_root, storage_options=store.storage_options), configured=[])


def door_table(ns: LanceNamespace, store: ClaimStore, segments: list[str], *, announces: Callable[[str], bool], database: Database) -> DoorTable:
    """The table ``segments`` names now, whose writes the emitter judges by ``announces``, and whose commits judge the
    contract the catalog's ``database`` holds for it (`catalog_pool`)."""
    return DoorTable(
        ns,
        store,
        resolve(ns, store, segments),
        judge=record_judge(store),
        announces=announces,
        file_commit=commit_filer(store),
        database=database,
    )
