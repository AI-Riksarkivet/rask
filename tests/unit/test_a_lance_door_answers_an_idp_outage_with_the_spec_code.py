"""When the identity provider is down, the catalog answers 503 with the code 17, which a Lance client reads.

The answer leaves out which address failed. Only the log tells an operator, so each case checks the log line too.
"""

import json
import logging
import socket
import threading
from collections.abc import Awaitable, Callable, Iterator
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Final

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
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
    # On a thread, as FastAPI runs the door's dependency.
    return await run_in_threadpool(catalog_security.authenticate, request, settings, _credentials(bearer))


DOORS: Final[frozendict[str, _Door]] = frozendict(
    {
        "catalog-authenticate": _catalog,
    }
)


class _Fault(StrEnum):
    """What the provider fails to serve."""

    DISCOVERY_UNREACHABLE = "discovery-unreachable"
    KEY_SET_UNREACHABLE = "key-set-unreachable"


#: The warning logged for each fault.
LOGGED_AS: Final[frozendict[_Fault, str]] = frozendict(
    {
        _Fault.DISCOVERY_UNREACHABLE: "oidc_discovery_unreachable",
        _Fault.KEY_SET_UNREACHABLE: "oidc_jwks_unreachable",
    }
)


class _BrokenProvider(BaseModel):
    """A provider that fails with `fault`, and the verifier that asks it."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    fault: _Fault
    issuer: str
    verifier: OIDCVerifier


def _refusing_port() -> socket.socket:
    """A port that refuses connections. The socket stays bound so that no other process takes the port."""
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    return held


def _discovery(idp_url: str, /, **overrides: object) -> bytes:
    """A valid discovery document for `idp_url`, with the fields in `overrides` replaced."""
    return json.dumps({"issuer": idp_url, "jwks_uri": f"{idp_url}{JWKS_PATH}", **overrides}).encode()


def _documents(fault: _Fault, issuer: str) -> dict[str, bytes]:
    """What the provider serves by path. Any other path is a 404."""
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
    # Nobody checks the signature, because the provider fails first. Without a `kid` the keys would not be fetched.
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
