"""Maintenance signs in to the catalog with its pod's ServiceAccount token, and sends no header that claims a name.

Kubernetes rewrites the token file before the token's 600 seconds are over, so the file is read for every request.
"""

from pathlib import Path

import httpx
import pytest
import respx
from tests.vend_answers import vended

from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials
from maintenance.services.credentials import MaintenanceUnauthenticated


_CATALOG = "http://catalog:2333"
_URI = "s3://acme-bucket/db$t"
_VEND = f"{_CATALOG}/management/v1/table/db$t/credentials"
_SCOPED = {"aws_access_key_id": "VENDEDKEY", "aws_secret_access_key": "vended-secret-9f3a"}


def _settings() -> MaintenanceSettings:
    return MaintenanceSettings(MAINTENANCE_CATALOG_URL=_CATALOG)


def _vend_door() -> respx.Route:
    payload = vended(_SCOPED, location=_URI)
    return respx.post(_VEND, params={"tier": "maintain"}).mock(return_value=httpx.Response(200, json=payload))


@respx.mock
def test_each_vend_presents_the_token_the_kubelet_last_wrote_and_no_claimed_name(catalog_identity_token: Path) -> None:
    settings = _settings()
    door = _vend_door()

    credentials.PassVends().write_options_for(_URI, settings, table_id="db$t")
    catalog_identity_token.write_text("sa-token-two\n")
    credentials.PassVends().write_options_for(_URI, settings, table_id="db$t")

    sent = [call.request.headers for call in door.calls]
    assert [headers.get("authorization") for headers in sent] == ["Bearer sa-token-one", "Bearer sa-token-two"]
    assert all("x-lance-service-identity" not in headers for headers in sent)


@respx.mock
@pytest.mark.usefixtures("respx_allows_unused_routes")
def test_an_unreadable_token_stops_the_pass_as_unauthenticated_and_sends_nothing(catalog_identity_token: Path) -> None:
    door = _vend_door()
    catalog_identity_token.unlink()

    with pytest.raises(MaintenanceUnauthenticated, match="cannot present its catalog credential"):
        credentials.PassVends().write_options_for(_URI, _settings(), table_id="db$t")

    assert not door.called
