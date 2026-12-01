"""Unit tests for the lineage service's auth gate (audit ``w8u4rc2tg``, P0 #1/#2).

Infra-free: no catalog, no network. Drives the async gate with stdlib ``asyncio.run`` (the project
convention — see ``test_fga_resilience.py``) and fakes the OpenFGA check, the OIDC verifier and the store.

Covers:
* fail-closed config (a half-configured auth layer is a startup error),
* authn (off → open; on → token required / verified / fail-closed when unwired),
* author-forgery prevention (the verified subject overrides any body-claimed author),
* output-scoped ingest authorization.
"""

import asyncio
import uuid
from collections.abc import Collection
from contextlib import AbstractContextManager, nullcontext
from typing import Any, cast

import pytest
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from lance_namespace import PermissionDeniedError, ServiceUnavailableError, UnauthenticatedError
from lineage_lane import decided
from pydantic import ValidationError

from lakehouse.governed import fga_ids
from lakehouse.governed.decider import OpenFgaDecider
from lakehouse.governed.idp_identity import IdpVerifier
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.governed.oidc import OIDCVerifier
from lakehouse.governed.settings import OidcProvider
from lineage.api import fga_deps, security
from lineage.core.config import LineageSettings
from lineage.models import RunEvent
from lineage.services.provenance import ProvenanceStore
from tests.callers import person
from tests.unit.no_uuids import NO_CATALOG_NAMES


_ISSUER = "https://idp.example.com"


def _uuid(name: str) -> str:
    """The uuid the catalog minted for the table ``name`` (ADR 0173 §10)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _object(name: str) -> str:
    """The object the table ``name``'s grants are held by, ``table:<uuid>`` ([[LH-524]])."""
    return fga_ids.table_object(_uuid(name))


def _settings(**values: Any) -> LineageSettings:
    """Build settings from field names (``model_validate`` runs the fail-closed validator)."""
    return LineageSettings.model_validate(values)


def _request(**state: object) -> Request:
    """A request to an app whose state holds ``state`` (the gate reads ``oidc``/``decider``)."""
    app = FastAPI()
    for name, value in state.items():
        setattr(app.state, name, value)
    return Request({"type": "http", "app": app, "method": "GET", "path": "/", "headers": []})


def _creds(value: str = "tok") -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=value)


_FULL_AUTH = {
    "oidc_enabled": True,
    "oidc_issuer": _ISSUER,
    "oidc_audience": "lance",
    "oidc_idp_id": "dex",
    "oidc_connectors": {"local": "dex"},
    "fga_enabled": True,
    "fga_store_id": "store",
}


# --------------------------------------------------------------------------- #
# Fail-closed config
# --------------------------------------------------------------------------- #


def test_oidc_enabled_requires_issuer_and_audience() -> None:
    with pytest.raises(ValidationError):
        _settings(oidc_enabled=True, oidc_idp_id="dex", oidc_connectors={"local": "dex"})


def test_fga_enabled_requires_oidc() -> None:
    with pytest.raises(ValidationError):
        _settings(fga_enabled=True, oidc_enabled=False)


# --------------------------------------------------------------------------- #
# authenticate (authn)
# --------------------------------------------------------------------------- #


def test_authenticate_enabled_unwired_verifier_fails_closed() -> None:
    settings = _settings(oidc_enabled=True, oidc_issuer=_ISSUER, oidc_audience="lance", oidc_idp_id="dex", oidc_connectors={"local": "dex"})
    with pytest.raises(ServiceUnavailableError):
        security.authenticate(_request(), settings, _creds())


def test_authenticate_enabled_verifies_token(dex_issuer: Any) -> None:  # noqa: ANN401 — the root conftest's DexIssuer
    """The caller is the person the verifier the lifespan installs reads off a token the issuer signed."""
    provider = OidcProvider(issuer=dex_issuer.issuer, idp_id="dex", connectors={"local": "dex"})
    settings = _settings(
        oidc_enabled=True, oidc_issuer=dex_issuer.issuer, oidc_allow_insecure=True, oidc_audience="lance", oidc_idp_id="dex", oidc_connectors={"local": "dex"}
    )
    verifier = IdpVerifier(OIDCVerifier(dex_issuer.issuer, "lance", 300, allow_insecure=True), [provider])
    token = security.authenticate(_request(oidc=verifier), settings, _creds(dex_issuer.mint("dee", connector="local", audience="lance")))
    assert token is not None
    assert token.subject == "dex~dee"


# --------------------------------------------------------------------------- #
# enforce_author (provenance forgery prevention)
# --------------------------------------------------------------------------- #


def _table(name: str) -> dict[str, Any]:
    """A governed table as the catalog names it on an event: its name, and its uuid in the ``rask_lance`` facet."""
    return {"namespace": "silver", "name": name, "facets": {"rask_lance": {"tableUuid": _uuid(name)}}}


def _event(claimed_author: str = "anon", outputs: list[str] | None = None, inputs: list[str] | None = None) -> RunEvent:
    return RunEvent.model_validate(
        {
            "eventType": "COMPLETE",
            "eventTime": "2026-06-24T00:00:00Z",
            "run": {"runId": "r1", "facets": {"rask_author": {"name": claimed_author}}},
            "job": {"namespace": "jobs", "name": "promote"},
            "inputs": [_table(n) for n in (inputs or [])],
            "outputs": [_table(n) for n in (outputs or [])],
        }
    )


# --------------------------------------------------------------------------- #
# Handler-body behavior the route-dependency introspection can't see: ingest must bind the verified author.
# --------------------------------------------------------------------------- #


class _FakeStore:
    """The store surface the ingest door reaches: what was recorded."""

    def __init__(self) -> None:
        self.recorded: RunEvent | None = None

    async def record(self, event: RunEvent, *, aliased: Collection[str]) -> None:
        self.recorded = event

    async def run_author(self, _run_id: str) -> str | None:
        return None


def test_ingest_handler_binds_verified_author() -> None:
    from lineage.api.v1.endpoints.ingest import ingest_event

    repo = _FakeStore()
    event = _event(claimed_author="attacker")
    asyncio.run(
        ingest_event(
            body=event.model_dump(by_alias=True),
            request=_request(),
            provenance=cast(ProvenanceStore, repo),
            settings=_settings(),
            token=person("real-user"),
            names=NO_CATALOG_NAMES,
            bearer=None,
            decider=None,
        )
    )
    assert repo.recorded is not None and repo.recorded.author == "dex~real-user"  # body claim overridden


def test_ingest_handler_keeps_body_author_when_oidc_off() -> None:
    from lineage.api.v1.endpoints.ingest import ingest_event

    repo = _FakeStore()
    event = _event(claimed_author="claimed")
    asyncio.run(
        ingest_event(
            body=event.model_dump(by_alias=True),
            request=_request(),
            provenance=cast(ProvenanceStore, repo),
            settings=_settings(),
            token=None,
            names=NO_CATALOG_NAMES,
            bearer=None,
            decider=None,
        )
    )
    assert repo.recorded is not None and repo.recorded.author == "claimed"


# --------------------------------------------------------------------------- #
# #2 — output-scoped ingest authz: a producer may only record provenance for
# outputs it can WRITE (can_write_data), not just that it's authenticated.
# --------------------------------------------------------------------------- #


def test_output_authz_with_no_decider_fails_closed() -> None:
    with pytest.raises(ServiceUnavailableError, match="authorization service is not available"):
        asyncio.run(fga_deps.enforce_output_authz(_event(outputs=["a$b"]), _request(decider=None).app, _settings(**_FULL_AUTH), token=person()))


def test_output_authz_output_less_still_requires_auth() -> None:
    # REGRESSION (bug hunt 2026-07-13): an event with NO outputs must STILL require a valid principal.
    # The pre-fix code short-circuited (`if not outputs: return`) BEFORE the auth checks, so an
    # unauthenticated caller could record a forged inputs-only run in the governed feed.
    with pytest.raises(UnauthenticatedError):
        asyncio.run(
            fga_deps.enforce_output_authz(
                _event(inputs=["a$b"]), _request(decider=OpenFgaDecider(cast("Any", object()))).app, _settings(**_FULL_AUTH), token=None
            )
        )


# --- A service principal on the HTTP ingest ----------------------------------------------------------
# An in-cluster producer with no bus user (a user's pipeline job on its own compute, ADR 0155) POSTs the HTTP ingest with
# its pod's projected token, which the door verifies into a `ServicePrincipal` (`lakehouse.governed.machine_identity`).
# The door itself is driven over HTTP in `services/lineage/tests/test_a_claimed_service_name_authenticates_nobody.py`;
# this pins what the ingest gates do with the principal it hands them.


_SERVICE_ACCOUNT = "system:serviceaccount:default:rask-sa-pipeline"
#: The OpenFGA subject the service principal above is.
_SERVICE = f"kubernetes~{_SERVICE_ACCOUNT}"


def _service_run() -> RunEvent:
    """A run the service principal posts, writing `gold$scores`."""
    return RunEvent.model_validate(
        {
            "eventType": "COMPLETE",
            "eventTime": "2026-07-13T09:00:00+00:00",
            "producer": "https://github.com/Borg93/lance-ns",
            "run": {"runId": "11111111-1111-5111-8111-111111111111", "facets": {}},
            "job": {"namespace": "pipelines", "name": "score.daily"},
            "inputs": [],
            "outputs": [{"namespace": "gold", "name": "gold$scores", "facets": {"rask_lance": {"tableUuid": _uuid("gold$scores")}}}],
        }
    )


@pytest.mark.parametrize(
    ("held", "outcome"),
    [
        pytest.param({(_SERVICE, "writer", _object("gold$scores"))}, nullcontext(), id="the-service-writes-the-output"),
        pytest.param(set(), pytest.raises(PermissionDeniedError), id="the-service-holds-nothing-on-the-output"),
    ],
)
def test_enforce_output_authz_bounds_a_service_principal_by_its_own_rung(
    held: set[tuple[str, str, str]],
    outcome: AbstractContextManager[object],
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
) -> None:
    """A service records provenance only for what its rung (`writer` on the output's namespace) permits.

    The bus route authorizes the subject the event's signature binds (`enforce_bus_authz`); this door authorizes the
    principal its bearer verified, so the decision is the service's own `can_write_data` on the output and never a
    person's. bob owns the output, so it is governed and a refusal is the service's own.
    """
    openfga_store.write((fga_ids.user_object("dex~bob"), "owner", _object("gold$scores")), *((fga_ids.user_object(u), r, o) for u, r, o in held))

    def authorize(decider: OpenFgaDecider) -> Any:  # noqa: ANN401 — the gate's coroutine
        # The feed lineage's lifespan always wires, here one holding no run, so the event founds its run.
        app = _request(decider=decider, provenance=_FakeStore()).app
        return fga_deps.enforce_output_authz(_service_run(), app, _settings(**_FULL_AUTH), token=ServicePrincipal.for_account(_SERVICE_ACCOUNT))

    with outcome:
        decided(openfga_store, authorize)
