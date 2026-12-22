"""A cascade confirming the namespaces it detached and a drop above it marking the same ones do not deadlock.

Both statements lock several rows, so they lock them in one order.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from uuid import UUID, uuid4

import psycopg
import pytest

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services import trashing
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.postgres_fixtures import ROLES, opened_pool
from tests.postgres_server import PostgresDatabase, PostgresServer


def test_a_confirm_beside_a_mark_of_the_same_namespaces_lands_and_so_does_the_mark(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path_factory: pytest.TempPathFactory
) -> None:
    low, high = sorted((str(uuid4()), str(uuid4())), key=UUID)
    inner, outer = uuid4().hex, uuid4().hex
    # The row of the higher uuid is written first, so a statement that takes rows as it scans them reaches it first.
    for namespace, name in ((high, "wh$a"), (low, "wh$a$b")):
        seeding.put_trash(postgres_database.url, namespace, name=name, kind="namespace", owed_step="drop", owed_by=inner, owed_since="now()", drop_id=inner)
    dropped = [trashing.Dropped(kind="namespace", uuid=uuid, dropped_as=name, dropped_by="dex~alice") for uuid, name in ((high, "wh$a"), (low, "wh$a$b"))]
    marks = partial(trashing.mark_dropped, objects=dropped, drop=outer, grace_days=7, force=False)
    confirms = partial(trashing.confirm_drops, object_uuids=[high, low], drop=inner)
    with (
        opened_pool(
            postgres,
            postgres_database,
            tmp_path_factory.mktemp("catalog"),
            catalog_credential,
            role=ROLES.catalog,
            application_name=DATABASE_APPLICATION_NAME,
            pool_size=2,
        ) as pool,
        psycopg.connect(postgres_database.url) as holder,
        ThreadPoolExecutor(2) as threads,
    ):
        # The mark waits for the lower row first in line, and the confirm behind it, holding whatever it took before.
        holder.execute("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %s FOR UPDATE", (low,))
        marking = threads.submit(pool.database.write_blocking, marks)
        until_waiting_on_a_lock(postgres_database, 1)
        confirming = threads.submit(pool.database.write_blocking, confirms)
        until_waiting_on_a_lock(postgres_database, 2)
        holder.commit()
        answers = [marking.exception(), confirming.exception() or confirming.result()]

    assert answers == [None, {low, high}]
