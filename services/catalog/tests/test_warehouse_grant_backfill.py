"""The backfill's own decisions: what it skips, what it reports, and what it refuses to guess.

The tuple SET is pinned next door in test_a_new_warehouse_is_granted_to_its_project_and_maintainers.py, shared with the create path so
the two cannot drift. What is tested here is the part only the backfill has: walking every warehouse that stands, as the
catalog's database holds them, and being honest about the ones it could not act on. A repair that half-ran and reported
success is how an estate ends up believing it is repaired.
"""

import pytest
from openfga_sdk import OpenFgaClient

from catalog.api import warehouse_grant_backfill
from catalog.api.authz import warehouse_grants
from catalog.core.config import Settings
from lakehouse.governed import fga_provision
from tests import seeding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase


#: A maintenance identity the release declares, whose rung each warehouse carries.
MAINTAINER = "kubernetes~system:serviceaccount:rask:rask-sa-maintenance"


async def _backfill(settings: Settings, client: OpenFgaClient | None) -> tuple[int, int, list[str]]:
    """One backfill under ``settings``, over the warehouses the catalog's database holds, as the lifespan runs it."""
    async with opened_catalog_database() as database:
        return await warehouse_grant_backfill.backfill(settings, client, database=database)


@pytest.mark.asyncio
async def test_fga_off_is_a_no_op_not_a_failure() -> None:
    """An estate without authorization has nothing to grant — and must not report a failure for it."""
    assert await _backfill(catalog_settings(), None) == (0, 0, [])


@pytest.mark.asyncio
async def test_no_declared_maintainers_is_a_no_op() -> None:
    """Empty by default. An estate that declares no maintenance identity and names no account of its own has no rung to
    grant or take back."""
    assert await _backfill(governed_settings(), _client()) == (0, 0, []), "the backfill walked an estate that declares nothing"


@pytest.mark.asyncio
async def test_an_estate_that_declares_only_its_own_accounts_still_runs_the_backfill(
    monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """`backfill` returns early when the release declares nothing. An estate that names its own accounts and no
    maintainer still has rungs to take back: a maintenance account that stopped vending writes keeps `maintenance` on
    every warehouse until a run revokes it, so the guard must not skip that estate.
    """
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "project": "acme"})
    converged: list[str] = []

    async def _converge(_client: OpenFgaClient, _settings: Settings, *, warehouse_id: str, project: str, actor: str) -> int:
        del project, actor
        converged.append(warehouse_id)
        return 0

    monkeypatch.setattr(warehouse_grants, "converge_warehouse_grants", _converge)

    assert (await _backfill(governed_settings(LANCE_OWN_ACCOUNTS=[MAINTAINER]), _client()), converged) == ((1, 0, []), ["wh-a"])


@pytest.mark.asyncio
async def test_one_failure_does_not_abandon_the_rest(monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """A single unreachable warehouse must not strand every warehouse after it in the walk."""
    for name in ("a", "boom", "z"):
        seeding.put_warehouse(catalog_database.url, {"id": name, "bucket": f"b-{name}", "project": "p"})
    calls: list[str] = []

    async def _flaky(_client: OpenFgaClient, _settings: Settings, *, warehouse_id: str, project: str, actor: str) -> int:
        del project, actor
        calls.append(warehouse_id)
        if warehouse_id == "boom":
            raise RuntimeError("openfga said no")
        return 2

    monkeypatch.setattr(warehouse_grants, "converge_warehouse_grants", _flaky)

    seen, written, failures = await _backfill(governed_settings(LANCE_FGA_MAINTAINERS=[MAINTAINER]), _client())

    assert calls == ["a", "boom", "z"], "the walk stopped at the failure"
    assert (seen, written) == (3, 4)
    assert len(failures) == 1 and "openfga said no" in failures[0]


def _client() -> OpenFgaClient:
    """The client the lifespan wires, never dialled: these tests are about the WALK, and the convergence is stubbed."""
    return fga_provision.make_client("http://openfga.test:8080", "store", "model", token_file=None)
