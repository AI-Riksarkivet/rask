"""A new warehouse is granted to its project and its maintainers at create, and a repair writes the same set."""

import asyncio
from secrets import token_hex
from typing import Any

import pytest

from catalog.api.authz import warehouse_grants
from catalog.api.authz.context import AuthzContext
from lakehouse.governed import fga_ids, fga_provision
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.machine_identity import ServicePrincipal
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog


def test_a_repair_converges_a_warehouse_to_the_grants_the_release_declares(openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """The repair takes the maintainer's rung back from an account the release has stopped declaring, and leaves that account's
    other grants and a client's own rung alone. It grants its caller nothing: whoever runs it must not become an owner."""
    declared = fga_ids.user_object("kubernetes~system:serviceaccount:rask:rask-sa-maintenance")
    dropped = fga_ids.user_object("kubernetes~system:serviceaccount:rask:rask-sa-lineage")
    client = fga_ids.user_object("kubernetes~system:serviceaccount:rask:rask-sa-a-tenant-service")
    openfga_store.write((dropped, "maintenance", "warehouse:wh1"), (dropped, "reader", "warehouse:wh1"), (client, "maintenance", "warehouse:wh1"))
    settings = governed_settings(
        LANCE_FGA_MAINTAINERS=["kubernetes~system:serviceaccount:rask:rask-sa-maintenance"],
        LANCE_OWN_ACCOUNTS=["kubernetes~system:serviceaccount:rask:rask-sa-maintenance", "kubernetes~system:serviceaccount:rask:rask-sa-lineage"],
    )

    async def _repair() -> None:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as store:
            await warehouse_grants.converge_warehouse_grants(store, settings, warehouse_id="wh1", project="acme", actor="system:warehouse-grant-backfill")

    asyncio.run(_repair())

    assert openfga_store.tuples() == {
        ("project:acme", "project", "warehouse:wh1"),
        ("warehouse:wh1", "child", "project:acme"),
        (declared, "maintenance", "warehouse:wh1"),
        (dropped, "reader", "warehouse:wh1"),
        (client, "maintenance", "warehouse:wh1"),
    }


_PERSON = person("alice")
_MACHINE = ServicePrincipal.for_account("system:serviceaccount:etl:loader")


@pytest.mark.parametrize(
    ("creator", "owners"),
    [
        pytest.param(_PERSON, {("user:dex~alice", "owner", "warehouse:wh1")}, id="a-person-owns-the-warehouse-they-create"),
        pytest.param(_MACHINE, set(), id="a-machine-owns-nothing-its-project-administers-what-it-creates"),
    ],
)
def test_creating_a_warehouse_grants_it(
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    creator: PersonPrincipal | ServicePrincipal,
    owners: set[tuple[str, str, str]],
) -> None:
    """Maintenance reaches a tenant's tables only through its tuple on the warehouse, so that one is written at create.

    A machine that creates a warehouse holds nothing on it: its project's admins own it through the project edge. Nobody is
    made an admin of the project by creating a warehouse in it.
    """
    settings = governed_settings(LANCE_FGA_MAINTAINERS=["kubernetes~system:serviceaccount:rask:rask-sa-maintenance"])

    async def _create() -> None:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as store:
            await warehouse_grants.seed_warehouse(AuthzContext(client=store, settings=settings, token=creator), warehouse_id="wh1", project="acme")

    asyncio.run(_create())

    assert openfga_store.tuples() == owners | {
        ("project:acme", "project", "warehouse:wh1"),
        ("warehouse:wh1", "child", "project:acme"),
        ("user:kubernetes~system%3Aserviceaccount%3Arask%3Arask-sa-maintenance", "maintenance", "warehouse:wh1"),
    }


def test_deleting_a_warehouse_removes_its_projects_link_to_it(administered: tuple[GovernedCatalog, ControlEmitterDouble]) -> None:
    """A read of the warehouse's tuples does not return the one on its project, so the delete has to find that one itself."""
    catalog, _ = administered
    assert catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root")).status_code == 200
    before = catalog.store.tuples()
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert catalog.client.post("/management/v1/warehouses", json=body, headers=catalog.bearer("root")).status_code == 200
    link = {("project:acme", "project", "warehouse:acme-wh"), ("warehouse:acme-wh", "child", "project:acme")}
    assert link <= catalog.store.tuples()

    deleted = catalog.client.delete("/management/v1/warehouses/acme-wh", headers=catalog.bearer("root"))

    assert (deleted.status_code, catalog.store.tuples()) == (200, before), deleted.text
