"""The cluster ServiceAccount issuer's discovery document and key set, served to a verifier that sends no credential.

OpenFGA (v1.18.3) fetches its issuer's documents with a bare HTTP client and refuses to start when that fails, and a
Kubernetes API server may serve them only to a bearer it knows. This app fetches both with its own token and serves them
openly; both are public material. OpenFGA names this app as its issuer URL and the cluster issuer, which the tokens still
carry in `iss`, as an alias.
"""

import logging
import ssl
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from functools import partial
from typing import Annotated, Any, Final, cast

import httpx
from fastapi import Depends, FastAPI, Request
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.governed.machine_identity import IdentityTokenUnavailableError, identity_bearer
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from lakehouse.process.draining import arm_drain_on_sigterm
from lakehouse.process.health import Dependency, HealthWatch
from lakehouse.process.lifecycle import mark_draining, mark_started
from lakehouse.process.log_handler import setup_logging
from lakehouse.process.probes import make_probes_router
from lakehouse.process.supervision import Supervisor
from lakehouse.schemas.health import Readiness


log = logging.getLogger(__name__)


DISCOVERY_PATH: Final = "/.well-known/openid-configuration"
#: The path the Kubernetes API server serves its key set at.
JWKS_PATH: Final = "/openid/v1/jwks"
#: How long one wait on the issuer may take: it is the cluster's own API server.
_UPSTREAM_TIMEOUT_SECONDS: Final = 10.0


class IssuerMirrorSettings(BaseSettings):
    """Where the issuer is, how the mirror authenticates to it, and the URL verifiers reach the mirror by."""

    model_config = SettingsConfigDict(frozen=True, validate_by_name=True, validate_by_alias=True)

    issuer: str = Field(alias="RASK_ISSUER_MIRROR_ISSUER")
    public_url: str = Field(alias="RASK_ISSUER_MIRROR_PUBLIC_URL")
    token_file: str = Field(alias="RASK_ISSUER_MIRROR_TOKEN_FILE")
    ca_file: str | None = Field(default=None, alias="RASK_ISSUER_MIRROR_CA_FILE")


async def _upstream(request: Request) -> httpx.AsyncClient:
    return cast("httpx.AsyncClient", request.app.state.upstream)  # Starlette types no state attribute


UpstreamDep = Annotated[httpx.AsyncClient, Depends(_upstream)]


class IssuerUnansweredError(ServiceUnavailableError):
    """The issuer did not answer the mirror's own fetch with the document (503).

    The issuer's address and answer are logged before the raise, since the body a caller reads is redacted.
    """


class _Discovery(BaseModel):
    """The issuer's discovery document; every field but `jwks_uri` is served on unread."""

    model_config = ConfigDict(extra="allow")

    jwks_uri: str


class _KeySet(BaseModel):
    """The issuer's key set (RFC 7517 § 5), served as the issuer answered it."""

    model_config = ConfigDict(extra="allow")

    keys: list[dict[str, Any]]


async def _fetch[M: BaseModel](client: httpx.AsyncClient, url: str, token_file: str, *, shape: type[M]) -> M:
    """One GET to the issuer with the mirror's token, read from its file now because the kubelet rotates it.

    Raises:
        ServiceUnavailableError: The mirror's own token cannot be read.
        IssuerUnansweredError: The issuer did not answer 200 with a body of `shape`.
    """
    try:
        response = await client.get(url, headers=identity_bearer(token_file))
    except IdentityTokenUnavailableError as exc:
        # The cause names the token file's path, and this door answers callers with no credential.
        log.exception("issuer_mirror_token_unreadable")
        raise ServiceUnavailableError("the mirror's own token cannot be read") from exc
    except httpx.HTTPError as exc:
        log.warning("issuer_mirror_upstream_unanswered", extra={"url": url, "error": f"{type(exc).__name__}: {exc}"[:300]})
        raise IssuerUnansweredError(f"the issuer did not answer {url}: {exc}") from exc
    if response.status_code != 200:
        log.warning("issuer_mirror_upstream_unanswered", extra={"url": url, "status": response.status_code})
        raise IssuerUnansweredError(f"the issuer answered {response.status_code} to {url}")
    try:
        return shape.model_validate_json(response.content)
    except ValidationError as exc:
        log.warning("issuer_mirror_upstream_unanswered", extra={"url": url, "status": response.status_code, "error": str(exc)[:300]})
        raise IssuerUnansweredError(f"the issuer answered {url} with a body that is not its {shape.__name__.lstrip('_').lower()}") from exc


async def _discovered(client: httpx.AsyncClient, settings: IssuerMirrorSettings) -> _Discovery:
    """The issuer's discovery document, fetched now."""
    return await _fetch(client, f"{settings.issuer.rstrip('/')}{DISCOVERY_PATH}", settings.token_file, shape=_Discovery)


def _lifespan(settings: IssuerMirrorSettings) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """The mirror's lifespan: its upstream client, and the health watch `/readyz` answers from."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        verify: ssl.SSLContext | bool = ssl.create_default_context(cafile=settings.ca_file) if settings.ca_file else True
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(httpx.AsyncClient(verify=verify, timeout=_UPSTREAM_TIMEOUT_SECONDS))
            loops = await stack.enter_async_context(Supervisor())
            app.state.upstream = client
            issuer_answers = Dependency(name="issuer", read=partial(_discovered, client, settings), required=True)
            app.state.health = HealthWatch([issuer_answers])
            # One read before the start, so the first probe answers what the issuer said.
            await app.state.health.check(issuer_answers)
            app.state.health.watch(loops)
            mark_started(app)
            # uvicorn reaches the teardown only once it has drained, so the flag is flipped at SIGTERM.
            disarm = arm_drain_on_sigterm(app)
            try:
                yield
            finally:
                mark_draining(app)
                disarm()

    return lifespan


async def _ready(request: Request) -> Readiness:
    return cast("HealthWatch", request.app.state.health).readiness()  # Starlette types no state attribute


def create_app(settings: IssuerMirrorSettings | None = None) -> FastAPI:
    """The mirror app; `settings` defaults to the environment's, as `uvicorn --factory` passes none.

    It caches nothing: each request fetches from the issuer.
    """
    setup_logging()
    resolved = settings or IssuerMirrorSettings()
    app = FastAPI(lifespan=_lifespan(resolved), docs_url=None, redoc_url=None, openapi_url=None, telemetry=FRAMEWORK_TELEMETRY_OFF)
    install_problem_handlers(app, log)
    app.include_router(make_probes_router(_ready))

    @app.get(DISCOVERY_PATH)
    async def discovery(client: UpstreamDep) -> dict[str, Any]:
        document = await _discovered(client, resolved)
        return {**document.model_dump(), "jwks_uri": f"{resolved.public_url.rstrip('/')}{JWKS_PATH}"}

    @app.get(JWKS_PATH)
    async def jwks(client: UpstreamDep) -> dict[str, Any]:
        document = await _discovered(client, resolved)
        return (await _fetch(client, document.jwks_uri, resolved.token_file, shape=_KeySet)).model_dump()

    return app


__all__ = [
    "DISCOVERY_PATH",
    "JWKS_PATH",
    "IssuerMirrorSettings",
    "IssuerUnansweredError",
    "UpstreamDep",
    "create_app",
]
