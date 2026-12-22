"""With sign-in on, the catalog answers only a caller whose token the issuer signed and still accepts."""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from catalog.api.dependencies import request_settings
from catalog.core.config import Settings
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.governed.auth_lifespan import person_verifier
from lakehouse.governed.idp_identity import IdpVerifier
from tests.app_state import app_of
from tests.catalog_settings import governed_settings


#: The audience of the test issuer's tokens, and the connector its people sign in through.
_AUDIENCE = "lance-catalog"
_CONNECTOR = "local"


def _enabled_settings() -> Settings:
    """Sign-in on and authorization off."""
    return governed_settings(fga_enabled=False)


def _issued_by(issuer: str) -> Settings:
    """The same settings trusting `issuer`."""
    return governed_settings(fga_enabled=False, oidc_issuer=issuer, oidc_audience=_AUDIENCE, oidc_allow_insecure=True)


def _verifier(settings: Settings) -> IdpVerifier:
    """The verifier the catalog builds at its start. It fetches no key until it verifies a token."""
    assert settings.oidc_audience is not None
    return person_verifier(settings, settings.oidc_person_providers, settings.oidc_audience)


@pytest.mark.parametrize(
    ("method", "path", "body", "headers"),
    [
        pytest.param("GET", "/v1/table", None, {}, id="a-read"),
        pytest.param("GET", "/v1/table", None, {"Authorization": "Bearer "}, id="a-bearer-with-no-token"),
        # The caller is judged before the body is read, so broken JSON with no token is answered 401.
        pytest.param("POST", "/v1/namespace/ns/create", b"{not json", {"Content-Type": "application/json"}, id="a-body-it-never-reads"),
    ],
)
def test_oidc_enabled_missing_token_is_401_problem_json(
    client: TestClient, caplog: pytest.LogCaptureFixture, method: str, path: str, body: bytes | None, headers: dict[str, str]
) -> None:
    """The audit trail tells a missing token from a refused one."""
    app_of(client).dependency_overrides[request_settings] = _enabled_settings
    app_of(client).state.oidc = _verifier(_enabled_settings())
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    resp = client.request(method, path, content=body, headers=headers)
    assert resp.status_code == 401, resp.text
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["code"] == 16  # UNAUTHENTICATED
    reasons = [record.__dict__.get("audit.reason") for record in caplog.records if record.name == AUDIT_LOGGER]
    assert reasons == ["missing_token"], f"the trail does not say the caller presented no token: {reasons}"


@pytest.mark.parametrize("missing", ["issuer", "audience"])
def test_settings_rejects_enabled_oidc_without_provider(missing: str) -> None:
    kwargs: dict[str, object] = {"oidc_issuer": "https://idp.example", "oidc_audience": "lance", "oidc_idp_id": "dex", "oidc_connectors": {"local": "dex"}}
    kwargs[f"oidc_{missing}"] = None
    with pytest.raises(ValueError, match="OIDC"):
        Settings.model_validate({"oidc_enabled": True, "s3_access_key_id": "x", "s3_secret_access_key": "x", **kwargs})


def test_settings_rejects_fga_without_oidc() -> None:
    # Authorization needs to know who is asking.
    with pytest.raises(ValueError, match="OIDC"):
        Settings.model_validate({"fga_enabled": True, "s3_access_key_id": "x", "s3_secret_access_key": "x"})


def test_a_token_the_issuer_no_longer_vouches_for_is_401_problem_json(client: TestClient, dex_issuer: Any) -> None:  # noqa: ANN401 — the root conftest's DexIssuer
    """The token expired an hour ago."""
    settings = _issued_by(dex_issuer.issuer)
    app_of(client).dependency_overrides[request_settings] = lambda: settings
    app_of(client).state.oidc = _verifier(settings)
    expired = dex_issuer.mint("alice", connector=_CONNECTOR, audience=_AUDIENCE, ttl=-3600)

    resp = client.get("/v1/table", headers={"Authorization": f"Bearer {expired}"})

    assert (resp.status_code, resp.headers["content-type"].split(";")[0], resp.json()["code"]) == (401, "application/problem+json", 16), resp.text
