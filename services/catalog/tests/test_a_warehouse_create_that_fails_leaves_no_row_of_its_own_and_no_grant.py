"""A warehouse create that fails leaves no row of its own and no grant ([[LH-617]], ADR 0230 §6).

A create writes its row, its row in the bucket's own catalog and its grants inside one transaction, the grants before
the commit so that no warehouse stands without them. When the grant fails, or the database refuses the commit, no row
of the create's stands, so the grants it wrote name a warehouse that does not exist, and the create takes them back. A
create that brings back a warehouse deleted with its bytes kept replaces that deleted row in its transaction, so a
refused commit puts the deleted row back, which holds no grant. The bucket it provisioned and its catalog row stay, and
a create of the same warehouse made again keeps both. A refused commit is staged on the database as a constraint the
write breaks: a deferred check on the warehouses table, which refuses the transaction at its commit, once everything
before the commit has been written.
"""

from collections.abc import Callable
from secrets import token_hex
from typing import Any, LiteralString

import psycopg
import pytest
from lance_namespace import ServiceUnavailableError

from catalog.api.authz import warehouse_grants
from tests import seeding
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


#: A deferred check on the warehouses table that refuses every insert's transaction at its commit.
_REFUSED_AT_THE_COMMIT: tuple[LiteralString, ...] = (
    "CREATE FUNCTION rask.refused_at_the_commit() RETURNS trigger LANGUAGE plpgsql AS "
    "$$ BEGIN RAISE EXCEPTION 'refused at the commit' USING ERRCODE = 'check_violation'; END $$",
    "CREATE CONSTRAINT TRIGGER refused_at_the_commit AFTER INSERT ON rask.warehouses DEFERRABLE INITIALLY DEFERRED "
    "FOR EACH ROW EXECUTE FUNCTION rask.refused_at_the_commit()",
)


def _its_commit_refused(database: PostgresDatabase, _monkeypatch: pytest.MonkeyPatch) -> None:
    with psycopg.connect(database.url, autocommit=True) as owner:
        for statement in _REFUSED_AT_THE_COMMIT:
            owner.execute(statement)


def _its_grant_failing(_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = warehouse_grants.seed_warehouse

    async def written_then_failed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the seed's own arguments
        await seed(*args, **kwargs)
        raise ServiceUnavailableError("the authorization store stopped answering")

    monkeypatch.setattr(warehouse_grants, "seed_warehouse", written_then_failed)


@pytest.mark.parametrize(
    ("deleted_first", "fail", "answer"),
    [
        pytest.param(False, _its_commit_refused, (500, 18), id="its-commit-refused"),
        pytest.param(False, _its_grant_failing, (503, 17), id="its-grant-failing-after-writing"),
        pytest.param(True, _its_commit_refused, (500, 18), id="its-commit-refused-bringing-a-deleted-warehouse-back"),
    ],
)
def test_a_create_that_fails_leaves_no_row_of_its_own_and_no_grant(  # noqa: PLR0913 — the fixtures and the case
    administered: tuple[GovernedCatalog, ControlEmitterDouble],
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    deleted_first: bool,
    fail: Callable[[PostgresDatabase, pytest.MonkeyPatch], None],
    answer: tuple[int, int],
) -> None:
    catalog, _ = administered
    made = catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root"))
    assert made.status_code == 200, made.text
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    if deleted_first:
        # Deleted with its bytes kept: its row stays, deleted, and a create of the same id, project and bucket brings it back.
        assert catalog.client.post("/management/v1/warehouses", json=body, headers=catalog.bearer("root")).status_code == 200
        assert catalog.client.delete("/management/v1/warehouses/acme-wh", headers=catalog.bearer("root")).status_code == 200
    before = (seeding.read_warehouse(catalog_database.url, "acme-wh"), catalog.store.tuples())
    fail(catalog_database, monkeypatch)

    refused = catalog.client.post("/management/v1/warehouses", json=body, headers=catalog.bearer("root"))

    left = (seeding.read_warehouse(catalog_database.url, "acme-wh"), catalog.store.tuples() - before[1])
    assert ((refused.status_code, refused.json()["code"]), left) == (answer, (before[0], set())), refused.text
