"""A pass writes to a table only with a credential that the catalog vended for that table.

Maintenance's own session reads the whole estate, so a pass without a vended credential must write nothing.
"""

import json
import logging
import traceback
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import lance
import pyarrow as pa
import pytest
import respx
from tests.vend_answers import vended

from lakehouse.process.log_handler import DiagnosticFormatter
from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials
from maintenance.services.credentials import MaintenanceDenied, MaintenanceUnauthenticated, TableNotGoverned, VendingNotDirect, VendUndecided
from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions


pytestmark = pytest.mark.usefixtures("catalog_identity_token")


CATALOG = "http://catalog:2333"
_TABLE = "acme-bronze$events"
_URI = "s3://acme-bucket/4c49d010_acme-bronze$events"
_DOOR = f"{CATALOG}/management/v1/table/{_TABLE}/credentials"
#: Unusual values, since a short secret could turn up in a log message by chance.
_SCOPED = {
    "aws_access_key_id": "VENDEDKEY",
    "aws_secret_access_key": "vended-secret-9f3a",
    "aws_session_token": "vended-token-7c1e",
    "aws_endpoint": "https://s3.public.example",
    "allow_http": "false",
}
_VEND = vended(_SCOPED, location=_URI)


def _settings() -> MaintenanceSettings:
    return MaintenanceSettings(MAINTENANCE_CATALOG_URL=CATALOG)


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    """The catalog. A request that no route matches fails the test."""
    with respx.mock() as mock:
        yield mock


def _door(router: respx.MockRouter) -> respx.Route:
    """The door that vends, matched only for the `maintain` tier: the store refuses a delete to a read credential."""
    return router.post(_DOOR, params={"tier": "maintain"})


def test_the_pass_is_signed_by_the_vended_credential_at_maintenances_own_store_address(router: respx.MockRouter) -> None:
    """The catalog vends the store address that clients outside the cluster use, so the pass keeps maintenance's own. A
    vend names no timeouts, so those are maintenance's too."""
    _door(router).mock(return_value=httpx.Response(200, json=_VEND))
    settings = _settings()

    options = credentials.PassVends().write_options_for(_URI, settings, table_id=_TABLE)

    assert settings.s3_endpoint.startswith("http://")
    assert options.in_clear() == {
        **_SCOPED,
        "aws_endpoint": settings.s3_endpoint,
        "aws_endpoint_url_s3": settings.s3_endpoint,
        "aws_s3_express": "false",
        "allow_http": "true",
        "aws_provider_scheme": "token",
        "aws_skip_signature": "false",
        "connect_timeout": "2000ms",
        "timeout": "30000ms",
        "client_max_retries": "0",
        "client_retry_timeout": "30",
    }


def test_the_credential_maintenance_holds_renders_neither_its_secret_nor_its_session_token(router: respx.MockRouter, caplog: pytest.LogCaptureFixture) -> None:
    _door(router).mock(return_value=httpx.Response(200, json=_VEND))
    held = credentials.PassVends().write_options_for(_URI, _settings(), table_id=_TABLE)

    refused = RuntimeError("the store refused the vend", held)
    with caplog.at_level(logging.WARNING, logger=credentials.logger.name):
        credentials.logger.warning("vend_refused %s %r", held, held, extra={"vended": held}, exc_info=refused)

    rendered = {
        "repr": repr(held),
        "str": str(held),
        "format": f"{held}",
        "model_dump": repr(held.model_dump()),
        "model_dump json": json.dumps(held.model_dump(mode="json")),
        "model_dump_json": held.model_dump_json(),
        "log": "\n".join(DiagnosticFormatter("%(message)s").format(record) for record in caplog.records),
        "error echo": "".join(traceback.format_exception(refused)),
    }
    secrets = (_SCOPED["aws_secret_access_key"], _SCOPED["aws_session_token"])
    assert [how for how, text in rendered.items() if any(secret in text for secret in secrets)] == []


@pytest.mark.parametrize(
    ("answer", "stopped_by"),
    [
        pytest.param(httpx.Response(200, json={"mode": "server_mediated"}), VendingNotDirect, id="server-mediated"),
        pytest.param(httpx.Response(404, json={"code": 0, "detail": "Not Found"}), VendingNotDirect, id="no-door-at-the-path"),
        pytest.param(httpx.Response(200, json={"mode": "direct", "credentials": {}}), VendUndecided, id="no-options"),
        pytest.param(
            httpx.Response(200, json=vended({**_SCOPED, "aws_secret_access_key": ""})),
            VendUndecided,
            id="half-a-credential",
        ),
        pytest.param(
            httpx.Response(200, json=vended({"aws_endpoint": "https://s3.public.example"})),
            VendUndecided,
            id="no-key-pair",
        ),
        pytest.param(httpx.Response(200, text="<html>"), VendUndecided, id="unparseable"),
        pytest.param(httpx.Response(429, json={"code": 21, "detail": "shed"}), VendUndecided, id="throttled"),
        pytest.param(httpx.Response(400, json={"code": 13, "detail": "bad tier"}), MaintenanceDenied, id="another-4xx"),
    ],
)
def test_an_answer_that_is_not_a_vend_stops_the_dataset(router: respx.MockRouter, answer: httpx.Response, stopped_by: type[Exception]) -> None:
    """A pass that went on would sign with maintenance's own session, which reaches the whole estate.

    `server_mediated`, or a 404 with code 0, means that this deployment vends nothing. An answer without a whole
    credential decides nothing, so the table is tried again later. Any other 4xx refuses this table.
    """
    _door(router).mock(return_value=answer)

    with pytest.raises(stopped_by) as caught:
        credentials.PassVends().write_options_for(_URI, _settings(), table_id=_TABLE)

    assert type(caught.value) is stopped_by


@pytest.mark.parametrize(
    ("status", "refused_as", "remedy"),
    [
        pytest.param(401, MaintenanceUnauthenticated, "service credential", id="unauthenticated"),
        pytest.param(403, MaintenanceDenied, "or no such table is registered", id="denied"),
    ],
)
def test_a_door_that_said_no_refuses_the_dataset_and_names_the_remedy(
    router: respx.MockRouter, status: int, refused_as: type[MaintenanceDenied], remedy: str
) -> None:
    """A 401 is about maintenance's own credential, and a 403 about the table. The catalog answers 403 for a table that does
    not exist too, so the message names both causes."""
    _door(router).mock(return_value=httpx.Response(status, json={}))

    with pytest.raises(MaintenanceDenied) as caught:
        credentials.PassVends().write_options_for(_URI, _settings(), table_id=_TABLE)

    assert type(caught.value) is refused_as
    assert remedy in str(caught.value) and _TABLE in str(caught.value), str(caught.value)


@pytest.mark.parametrize(("code", "name"), [(4, "TABLE_NOT_FOUND"), (1, "NAMESPACE_NOT_FOUND")])
def test_a_door_that_found_no_such_table_refuses_the_dataset(router: respx.MockRouter, code: int, name: str) -> None:
    """A dropped table answers this way too, and must keep its versions until it is undropped or purged."""
    _door(router).mock(return_value=httpx.Response(404, json={"code": code, "detail": "absent"}))

    with pytest.raises(TableNotGoverned) as caught:
        credentials.PassVends().write_options_for(_URI, _settings(), table_id=_TABLE)

    assert name in str(caught.value) and _TABLE in str(caught.value), str(caught.value)


def test_an_unreachable_catalog_stops_the_dataset_for_the_next_tick(router: respx.MockRouter) -> None:
    _door(router).mock(side_effect=httpx.ConnectError("no route to host"))

    with pytest.raises(VendUndecided, match="could not be asked"):
        credentials.PassVends().write_options_for(_URI, _settings(), table_id=_TABLE)


def test_a_pass_holding_no_vend_writes_nothing_whatever_it_finds(tmp_path: Path) -> None:
    uri = str(tmp_path / "t.lance")
    rows = pa.table({"id": pa.array([1], pa.int64())})
    lance.write_dataset(rows, uri)
    for _ in range(3):
        lance.write_dataset(rows, uri, mode="overwrite")

    result = expire_versions(ExpiryTarget(uri=uri, storage_options={}), ExpiryPolicy(older_than=timedelta(0), retain_versions=1))

    assert (result.reclaimable_versions, result.old_versions_removed, len(lance.dataset(uri).versions())) == (3, 0, 4)
