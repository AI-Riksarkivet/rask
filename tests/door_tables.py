"""The table a catalog door hands its handler, built without a request for a test that drives the handler's service."""

import uuid
from typing import Final

from lance_namespace import LanceNamespace

from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.services.table_claims import DoorTable, ResolvedTable, TableClaims, commit_filer, resolve
from lakehouse.database import Database
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records.control_root import ControlRoot
from tests import seeding


#: The Arrow body cap a write door's handler is handed: the setting's own default.
BODY_LIMIT: Final[int] = Settings.model_fields["max_body_bytes"].default


def record_judge(database: Database) -> BaseJudge:
    """The judge a door asks whether a table may declare a foreign base, over the base records in `database`."""
    return BaseJudge(database=database, configured=[])


def door_table(ns: LanceNamespace, store: ControlRoot, segments: list[str], *, database: Database) -> DoorTable:
    """The table `segments` names; its commits are judged by the data contract `database` holds for it."""
    claims = judged(store, database)
    return DoorTable(
        ns,
        claims,
        resolve(ns, database, segments),
        judge=record_judge(database),
        file_commit=commit_filer(database),
        database=database,
        originator=None,
    )


def judged(store: ControlRoot, database: Database) -> TableClaims:
    """The control root `store`, with the `database` a door reads its table's row from."""
    return TableClaims(control_root=store.control_root, storage_options=store.storage_options, database=database)


def held_and_resolved(ns: LanceNamespace, database: Database, database_url: str, segments: list[str]) -> ResolvedTable:
    """A table written straight to `ns`, resolved as a door resolves it.

    The row the create door would have left is written first, at the superuser's `database_url`, unless one holds the
    location already.
    """
    resolved = resolve(ns, database, segments)
    if resolved.location is None or resolved.claim is not None:
        return resolved
    seeding.put_table(database_url, str(uuid.uuid4()), name=CATALOG_DELIMITER.join(segments), location=resolved.location)
    return resolve(ns, database, segments)
