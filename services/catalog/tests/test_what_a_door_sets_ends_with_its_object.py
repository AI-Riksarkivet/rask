"""A data contract or a maintenance policy ends with its table or namespace, however the drop and the set interleave.

A drop that lands before the set's write has the set refused. One that lands after it waits for the set's commit and
deletes what it wrote. Here the drop deletes only the object's rows, on another pool, so the name still resolves.
"""

from collections.abc import AsyncGenerator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import psycopg
import pytest
from lance_namespace import ConcurrentModificationError
from sqlalchemy import event
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services import object_endings
from tests.app_state import app_of
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.database_credentials import IssuedCredential
from tests.governed_catalog import GovernedCatalog
from tests.postgres_fixtures import opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


_CONTRACT = {
    "apiVersion": "v3.0.2",
    "kind": "DataContract",
    "id": "t",
    "version": "1.0.0",
    "status": "active",
    "schema": [{"name": "t", "properties": [{"name": "id", "physicalType": "int64"}]}],
}
_LEFT = """
SELECT (SELECT count(*) FROM rask.contracts WHERE table_uuid = %(uuid)s::uuid)
     + (SELECT count(*) FROM rask.maintenance_policies WHERE key = %(uuid)s::text)
     + (SELECT count(*) FROM rask.governed_objects WHERE object_uuid = %(uuid)s::uuid)
"""


@pytest.mark.parametrize(
    ("moment", "answer"),
    [
        pytest.param("before-the-write", (409, ConcurrentModificationError.code), id="before-the-write"),
        pytest.param("before-the-commit", (200, None), id="before-the-commit"),
    ],
)
@pytest.mark.parametrize(
    ("kind", "door", "body"),
    [
        pytest.param("table", "contract/set", _CONTRACT, id="contract"),
        pytest.param("table", "policy/set", {"retain_versions": 3}, id="table-policy"),
        pytest.param("namespace", "policy/set", {"retain_versions": 3}, id="namespace-policy"),
    ],
)
def test_an_ending_beside_a_set_leaves_none_of_what_was_set(  # noqa: PLR0913 — the case and the database's fixtures
    administered: tuple[GovernedCatalog, ControlEmitterDouble],
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: Literal["table", "namespace"],
    door: str,
    body: dict[str, Any],
    moment: str,
    answer: tuple[int, int | None],
) -> None:
    catalog, _ = administered
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    name = "lance_catalog$db$t" if kind == "table" else "lance_catalog$db"
    uuid = catalog.uuid(kind, name, "alice")
    endings: list[Future[None]] = []
    database = app_of(catalog.client).state.database
    writing = database.writing

    with (
        opened_pool(
            postgres, catalog_database, tmp_path / "credential", catalog_credential, role=ROLES.catalog, application_name=DATABASE_APPLICATION_NAME
        ) as another,
        ThreadPoolExecutor(1) as beside,
    ):

        def end_the_object(*_: object) -> None:
            """Start the ending, and return once it is done or waits for the set's transaction."""
            if not endings:
                endings.append(beside.submit(another.run, object_endings.end_what_it_keeps, kind=kind, uuid=uuid))
                until_waiting_on_a_lock(catalog_database, 1, unless=endings[0].done)

        @asynccontextmanager
        async def writing_beside_an_ending() -> AsyncGenerator[AsyncSession]:
            async with writing() as session:
                if moment == "before-the-write":
                    end_the_object()
                else:
                    event.listen(session.sync_session, "before_commit", end_the_object)
                yield session

        monkeypatch.setattr(database, "writing", writing_beside_an_ending)
        answered = catalog.client.post(f"/management/v1/{kind}/{name}/{door}", json=body, headers=catalog.bearer("alice"))
        for ending in endings:
            ending.result(timeout=20)

    assert endings, f"the object was never ended beside the set: {answered.status_code} {answered.text}"
    with psycopg.connect(catalog_database.url) as reader:
        left = reader.execute(_LEFT, {"uuid": uuid}).fetchone()
    assert ((answered.status_code, answered.json().get("code")), left) == (answer, (0,)), answered.text
