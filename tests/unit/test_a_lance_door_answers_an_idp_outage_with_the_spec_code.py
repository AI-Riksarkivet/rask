"""A door that answers in the Lance taxonomy answers an IdP outage in it too: a 503 carrying the spec's `code` 17.

`lance_docs/ns_catalog/spec.yaml` requires `code` on `ErrorResponse`, which `ServiceUnavailableErrorResponse`
references, and a generated Lance client dispatches on it. Every door here raises `lance_namespace` errors for its own
refusals, so an outage answers in the same body, with the in-cluster URL the verifier could not use redacted as every
5xx detail is.

EVERY DOOR. Each door catches the verifier's `ProviderUnavailableError` by type, so every door meets an unreachable
discovery document. The key-set fault runs at one door: its discovery document names no signing algorithms, so it
walks the RFC 8414 fallback to the local allowlist.

AND ITS LOG LINE. The Lance body redacts the message, so the warning each site logs is the only place an operator sees
which fault it was. Each case asserts that event, which also proves the case reached the site it is named for.

THE VERIFIER IS REAL, and so is the IdP: a loopback HTTP server serving the broken document, or a port nothing accepts
on. Each door sits behind the problem handlers every app factory installs (`install_problem_handlers`), so the body
asserted is the one a client receives. The
catalog's door also has its own file, `services/catalog/tests/test_an_unreachable_idp_is_audited_as_ours.py`, because
it also audits the refusal.
"""

import json
import logging
import socket
import threading
from collections.abc import Awaitable, Callable, Iterator
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode
from pydantic import BaseModel, ConfigDict

from catalog.api import security as catalog_security
from catalog.core.config import Settings as CatalogSettings
from lakehouse.governed import oidc
from lakehouse.governed.idp_identity import IdpVerifier
from lakehouse.governed.oidc import OIDCVerifier
from lakehouse.governed.settings import OidcProvider
from lakehouse.problems.ns_errors import install_problem_handlers
from lineage.api import security as lineage_security
from lineage.core.config import LineageSettings
from lineage.services.catalog_client import CatalogClients
from lineage.services.provenance import ProvenanceStore
from tests.catalog_settings import DATABASE


AUDIENCE = "rask"
DISCOVERY_PATH = "/.well-known/openid-configuration"
JWKS_PATH = "/jwks"

type _Door = Callable[[Request, str, str], Awaitable[object]]


def _oidc_on(issuer: str) -> dict[str, object]:
    return {
        "RASK_OIDC_ENABLED": True,
        "RASK_OIDC_ISSUER": issuer,
        "RASK_OIDC_AUDIENCE": AUDIENCE,
        "RASK_OIDC_ALLOW_INSECURE": True,
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": {"local": "dex"},
    }


def _credentials(bearer: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=bearer)


async def _catalog(request: Request, issuer: str, bearer: str) -> object:
    settings = CatalogSettings.model_validate({"LANCE_S3_ACCESS_KEY_ID": "x", "LANCE_S3_SECRET_ACCESS_KEY": "y", **DATABASE, **_oidc_on(issuer)})
    return catalog_security.authenticate(request, settings, _credentials(bearer))


async def _lineage(request: Request, issuer: str, bearer: str) -> object:
    settings = LineageSettings.model_validate(_oidc_on(issuer))
    return lineage_security.authenticate(request, settings, _credentials(bearer))


DOORS: Final[frozendict[str, _Door]] = frozendict(
    {
        "catalog-authenticate": _catalog,
        "lineage-authenticate": _lineage,
    }
)


class _Fault(StrEnum):
    """A provider fault, named for the raise site in `oidc.py` it reaches."""

    DISCOVERY_UNREACHABLE = "discovery-unreachable"
    KEY_SET_UNREACHABLE = "key-set-unreachable"


#: The warning each fault's raise site logs.
LOGGED_AS: Final[frozendict[_Fault, str]] = frozendict(
    {
        _Fault.DISCOVERY_UNREACHABLE: "oidc_discovery_unreachable",
        _Fault.KEY_SET_UNREACHABLE: "oidc_jwks_unreachable",
    }
)


class _BrokenProvider(BaseModel):
    """An issuer whose provider fails with `fault`, and the verifier that meets the failure."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    fault: _Fault
    issuer: str
    verifier: OIDCVerifier


def _refusing_port() -> socket.socket:
    """A port bound and never listening, so a connect is refused at once and no other process can take it meanwhile."""
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    return held


def _discovery(idp_url: str, /, **overrides: object) -> bytes:
    """A sound discovery document for the IdP at `idp_url`, with `overrides` replacing its fields."""
    return json.dumps({"issuer": idp_url, "jwks_uri": f"{idp_url}{JWKS_PATH}", **overrides}).encode()


def _documents(fault: _Fault, issuer: str) -> dict[str, bytes]:
    """What the IdP serves for `fault`, by path; a path absent here answers 404."""
    match fault:
        case _Fault.KEY_SET_UNREACHABLE:
            return {DISCOVERY_PATH: _discovery(issuer)}
        case _Fault.DISCOVERY_UNREACHABLE:
            raise ValueError(f"{fault} is served by no IdP at all")


def _loopback_verifier(issuer: str) -> OIDCVerifier:
    return OIDCVerifier(issuer, AUDIENCE, cache_ttl=300, allow_insecure=True)


@pytest.fixture
def broken_provider(request: pytest.FixtureRequest) -> Iterator[_BrokenProvider]:
    fault = _Fault(request.param)
    if fault is _Fault.DISCOVERY_UNREACHABLE:
        with _refusing_port() as held:
            issuer = f"http://127.0.0.1:{held.getsockname()[1]}"
            yield _BrokenProvider(fault=fault, issuer=issuer, verifier=_loopback_verifier(issuer))
        return

    documents: dict[str, bytes] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = documents.get(self.path)
            self.send_response(404 if body is None else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib's own parameter name
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    issuer = f"http://127.0.0.1:{server.server_address[1]}"
    documents.update(_documents(fault, issuer))
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield _BrokenProvider(fault=fault, issuer=issuer, verifier=_loopback_verifier(issuer))
    finally:
        server.shutdown()
        server.server_close()


def _client(door: _Door, provider: _BrokenProvider) -> TestClient:
    app = FastAPI()
    install_problem_handlers(app, logging.getLogger(__name__))
    app.state.oidc = IdpVerifier(provider.verifier, [OidcProvider(issuer=provider.issuer, idp_id="dex", connectors={"local": "dex"})])
    # Never verified: every fault is met before a signature is checked. The `kid` carries it to the key-set fetch.
    claims = {"iss": provider.issuer, "sub": "gina", "aud": AUDIENCE, "iat": 0, "exp": 1 << 31}
    bearer = jwt.encode(claims, "a-signing-key-the-unreachable-idp-never-checks", algorithm="HS256", headers={"kid": "k1"})

    @app.get("/door")
    async def _door(request: Request) -> dict[str, str]:
        await door(request, provider.issuer, bearer)
        return {"door": "open"}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("broken_provider", "door"),
    [
        *(pytest.param(_Fault.DISCOVERY_UNREACHABLE, door, id=f"{_Fault.DISCOVERY_UNREACHABLE}-{name}") for name, door in DOORS.items()),
        pytest.param(_Fault.KEY_SET_UNREACHABLE, _catalog, id=f"{_Fault.KEY_SET_UNREACHABLE}-catalog-authenticate"),
    ],
    indirect=["broken_provider"],
)
def test_a_provider_the_door_cannot_use_is_a_503_with_the_spec_code(door: _Door, broken_provider: _BrokenProvider, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=oidc.__name__)

    response = _client(door, broken_provider).get("/door")

    assert response.status_code == 503, response.text
    assert response.json()["code"] == ErrorCode.SERVICE_UNAVAILABLE, response.text
    assert broken_provider.issuer not in response.text
    assert [record.getMessage() for record in caplog.records if record.name == oidc.__name__] == [LOGGED_AS[broken_provider.fault]]


def test_a_lineage_door_whose_catalog_token_cannot_be_read_is_a_503_with_the_spec_code(tmp_path: Path) -> None:
    """Lineage reads its own token for the catalog on every call; a token it cannot read is the spec's outage, and the
    body names no path the pod keeps it at."""
    missing = tmp_path / "catalog-token"
    settings = LineageSettings.model_validate({"LINEAGE_CATALOG_URL": "http://catalog.invalid", "RASK_CATALOG_IDENTITY_TOKEN_FILE": str(missing)})
    app = FastAPI()
    install_problem_handlers(app, logging.getLogger(__name__))

    @app.get("/door")
    async def _door() -> dict[str, str]:
        await ProvenanceStore.from_settings(settings, CatalogClients(settings.catalog_url)).ensure()
        return {"door": "open"}

    response = TestClient(app, raise_server_exceptions=False).get("/door")

    assert (response.status_code, response.headers["content-type"]) == (503, "application/problem+json"), response.text
    assert (response.json()["code"], response.json()["type"]) == (ErrorCode.SERVICE_UNAVAILABLE, "https://lance.org/problems/identitytokenunavailableerror")
    assert str(missing) not in response.text
