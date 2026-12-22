"""A credential to maintain a table is given only to maintenance, and one to write only to a writer.

The maintain credential reaches `_versions/` and may delete. With it, a writer could commit past the catalog.
"""

from collections.abc import Iterator

import pytest

from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.machine_identity import ServicePrincipal
from tests.app_state import app_of
from tests.governed_catalog import GovernedCatalog
from tests.vendor_double import RecordingVendor


#: The maintenance service, which is the caller in every case.
_MAINTENANCE = ServicePrincipal.for_account("system:serviceaccount:rask:maintenance")
TABLE = "lance_catalog$db$t"


@pytest.fixture
def governed(governed_catalog: GovernedCatalog) -> Iterator[tuple[GovernedCatalog, str]]:
    """Bob makes the table `db$t`, and then the maintenance service is the caller. Gives the catalog and the table's OpenFGA object."""
    from catalog.api import security
    from catalog.api.dependencies import get_vendor

    assert governed_catalog.create_in_the_estate("bob", "db").status_code == 200
    governed_catalog.create_table("bob", TABLE)
    table = f"table:{governed_catalog.uuid('table', TABLE, 'bob')}"
    app = app_of(governed_catalog.client)
    app.dependency_overrides[get_vendor] = lambda: RecordingVendor()
    app.dependency_overrides[security.authenticate] = lambda: _MAINTENANCE
    yield governed_catalog, table


_CREDENTIALS = f"/management/v1/table/{TABLE}/credentials"


@pytest.mark.parametrize(
    ("held", "door", "status"),
    [
        pytest.param({"maintenance": GovernedCatalog.ESTATE}, f"{_CREDENTIALS}?tier=maintain", 200, id="the-maintenance-identity-gets-the-maintain-tier"),
        pytest.param({"maintainer": "table"}, f"{_CREDENTIALS}?tier=maintain", 403, id="a-maintainer-is-refused-the-maintain-tier"),
        pytest.param({"writer": "table"}, f"{_CREDENTIALS}?tier=maintain", 403, id="a-writer-is-refused-the-maintain-tier"),
        pytest.param({"maintainer": "table"}, f"{_CREDENTIALS}?tier=write", 403, id="a-maintainer-is-refused-the-write-tier"),
        pytest.param({"writer": "table"}, f"{_CREDENTIALS}?tier=write", 200, id="a-writer-gets-the-write-tier"),
        pytest.param({"reader": "table"}, _CREDENTIALS, 200, id="a-reader-gets-the-read-tier"),
        pytest.param({}, f"{_CREDENTIALS}?tier=maintain", 403, id="holding-no-rung-is-refused-at-the-route"),
        pytest.param({"maintainer": "table"}, f"/v1/table/{TABLE}/query", 403, id="can-maintain-opens-no-data-read"),
    ],
)
def test_each_writing_tier_opens_to_its_own_rung_only(governed: tuple[GovernedCatalog, str], held: dict[str, str], door: str, status: int) -> None:
    """Maintenance may not read a table's rows, so the credentials door must not ask it for the right to read.

    A query does read rows, and stays closed to it.
    """
    catalog, table = governed
    if held:
        catalog.store.write(*((user_object(_MAINTENANCE.subject), rung, table if on == "table" else on) for rung, on in held.items()))

    resp = catalog.client.post(door, json={}) if door.endswith("/query") else catalog.client.post(door)

    assert resp.status_code == status, resp.text
    if status == 200:
        assert resp.json()["mode"] == "direct"
    else:
        assert resp.json()["code"] == 15, resp.text
