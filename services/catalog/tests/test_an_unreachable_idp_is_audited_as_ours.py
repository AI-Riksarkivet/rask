"""An identity provider the catalog cannot reach is a 503 audited as the catalog's own fault.

Audited as a refused token, an outage would leave a record against every caller, none of whose tokens was read.
"""

import logging
import socket
from collections.abc import Iterator

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from catalog.api import security
from catalog.api.dependencies import SettingsDep
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.governed.idp_identity import IdpVerifier
from lakehouse.governed.oidc import OIDCVerifier
from lakehouse.governed.settings import OidcProvider
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from tests.catalog_settings import catalog_settings


AUDIENCE = "lance-catalog"
CONNECTORS = {"local": "dex"}


@pytest.fixture
def unreachable_issuer() -> Iterator[str]:
    """A port bound and never listening: a connect is refused at once, and no other process can take it meanwhile."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{held.getsockname()[1]}"


def _client(verifier: IdpVerifier | None, issuer: str) -> TestClient:
    """The catalog's door behind the problem handlers `build_service_app` installs."""
    settings = catalog_settings(
        RASK_OIDC_ENABLED=True,
        RASK_OIDC_ISSUER=issuer,
        RASK_OIDC_AUDIENCE=AUDIENCE,
        RASK_OIDC_ALLOW_INSECURE=True,
        RASK_OIDC_IDP_ID="dex",
        RASK_OIDC_CONNECTORS=CONNECTORS,
    )
    app = FastAPI(telemetry=FRAMEWORK_TELEMETRY_OFF)
    install_problem_handlers(app, logging.getLogger(__name__))
    app.state.oidc = verifier
    app.dependency_overrides[SettingsDep.__metadata__[0].dependency] = lambda: settings

    @app.get("/gated")
    def _gated(token: security.CurrentToken) -> dict[str, str | None]:
        return {"subject": token.subject if token is not None else None}

    return TestClient(app, raise_server_exceptions=False)


def _bearer(issuer: str) -> dict[str, str]:
    token = jwt.encode(
        {"iss": issuer, "sub": "gina", "aud": AUDIENCE, "iat": 0, "exp": 1 << 31}, "a-signing-key-the-unreachable-idp-never-checks", algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def audit_trail(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    return caplog


def _audited_reasons(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [getattr(record, "audit.reason", None) for record in caplog.records if record.name == AUDIT_LOGGER]


def test_an_unreachable_issuer_and_no_verifier_at_all_answer_one_body(unreachable_issuer: str, audit_trail: pytest.LogCaptureFixture) -> None:
    verifier = IdpVerifier(
        OIDCVerifier(unreachable_issuer, AUDIENCE, cache_ttl=300, allow_insecure=True),
        [OidcProvider(issuer=unreachable_issuer, idp_id="dex", connectors=CONNECTORS)],
    )

    outage = _client(verifier, unreachable_issuer).get("/gated", headers=_bearer(unreachable_issuer))
    unwired = _client(None, unreachable_issuer).get("/gated", headers=_bearer(unreachable_issuer))

    assert (outage.status_code, outage.json()["code"]) == (503, 17), outage.text
    assert outage.json() == unwired.json()
    assert _audited_reasons(audit_trail) == ["verifier_unavailable", "verifier_unavailable"]


def test_a_token_from_an_issuer_the_catalog_does_not_trust_is_still_the_callers(unreachable_issuer: str, audit_trail: pytest.LogCaptureFixture) -> None:
    """Two issuers, because with one `_provider_for` resolves without reading the token."""
    verifier = IdpVerifier(
        OIDCVerifier([unreachable_issuer, f"{unreachable_issuer}/second"], AUDIENCE, cache_ttl=300, allow_insecure=True),
        [
            OidcProvider(issuer=unreachable_issuer, idp_id="dex", connectors=CONNECTORS),
            OidcProvider(issuer=f"{unreachable_issuer}/second", idp_id="second", connectors={"local": "second"}),
        ],
    )

    response = _client(verifier, unreachable_issuer).get("/gated", headers=_bearer("https://elsewhere.example.test"))

    assert response.status_code == 401, response.text
    assert _audited_reasons(audit_trail) == ["unknown_issuer"]
