"""The caller a bearer proves at a governed door, and the audit record each answer leaves.

A door admits a service's projected ServiceAccount token, verified against the cluster issuer, and a person's or a
client's token from an identity provider. The bearer's unverified `iss` picks the verifier, which then checks the
signature, audience and expiry. Every outcome writes one `authn` audit record.
"""

from typing import Protocol, cast

import jwt
from lance_namespace import ServiceUnavailableError, UnauthenticatedError
from starlette.datastructures import State

from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.idp_identity import IdpVerifier, PersonPrincipal
from lakehouse.governed.machine_identity import ServiceAccountVerifier, ServicePrincipal
from lakehouse.governed.oidc import ProviderUnavailableError, RefusedTokenError, claimed_issuer
from lakehouse.governed.settings import OidcSettings
from lakehouse.naming import ANONYMOUS


class NamedCaller(Protocol):
    """A verified caller, as far as naming it goes."""

    @property
    def subject(self) -> str: ...


def caller_subject(caller: NamedCaller | None) -> str:
    """The principal key that names `caller` in audit records, tuples and refusals; `ANONYMOUS` with authentication off."""
    return caller.subject if caller is not None else ANONYMOUS


def caller_of(state: State, settings: OidcSettings, bearer: str | None) -> PersonPrincipal | ServicePrincipal | None:
    """The caller `bearer` proves at the door whose app holds `state`; `None` with OIDC off.

    Raises:
        UnauthenticatedError: No bearer was presented, or the bearer proves nobody.
        ServiceUnavailableError: A verifier is missing, or cannot reach or trust its issuer. That is the deployment's
            fault, and the audit record says so.
    """
    if not settings.oidc_enabled:
        return None
    # Starlette types no state attribute, so both verifiers are cast.
    sa_verifier = cast("ServiceAccountVerifier | None", getattr(state, "sa_oidc", None))
    if bearer and _claims_the_service_account_issuer(bearer, settings, sa_verifier):
        return _proved(sa_verifier, bearer)
    verifier = cast("IdpVerifier | None", getattr(state, "oidc", None))
    if verifier is not None and not bearer:
        audit(AuditAction.AUTHN, AuditOutcome.FAILURE, reason="missing_token")
        raise UnauthenticatedError("Missing bearer token")
    return _proved(verifier, bearer or "")


def _claims_the_service_account_issuer(bearer: str, settings: OidcSettings, verifier: ServiceAccountVerifier | None) -> bool:
    """Whether the bearer's unverified `iss` is the ServiceAccount issuer.

    With no verifier built the configured issuer answers, so a ServiceAccount token is refused as an outage and never
    handed to the identity provider's verifier.
    """
    if verifier is not None:
        return verifier.issued(bearer)
    if not settings.sa_issuer:
        return False
    try:
        return claimed_issuer(bearer) == settings.sa_issuer.rstrip("/")
    except jwt.PyJWTError:
        return False


def _proved(verifier: IdpVerifier | ServiceAccountVerifier | None, bearer: str) -> PersonPrincipal | ServicePrincipal:
    """The principal `verifier` reads off `bearer`, each outcome recorded once."""
    if verifier is None:
        # OIDC is on and the boot built no verifier: refuse, since admitting would open the door.
        audit(AuditAction.AUTHN, AuditOutcome.FAILURE, reason="verifier_unavailable")
        raise ServiceUnavailableError("Authentication is enabled but unavailable")
    try:
        principal = verifier.verify(bearer)
    except ProviderUnavailableError as exc:
        audit(AuditAction.AUTHN, AuditOutcome.FAILURE, reason="verifier_unavailable")
        raise ServiceUnavailableError("Authentication is enabled but unavailable") from exc
    except RefusedTokenError as exc:
        audit(AuditAction.AUTHN, AuditOutcome.FAILURE, reason=exc.fault)
        raise UnauthenticatedError(str(exc)) from exc
    except Exception:
        # Every refusal a token earns is a `RefusedTokenError`, so this is a defect of the verifier's.
        audit(AuditAction.AUTHN, AuditOutcome.FAILURE, reason="verifier_unavailable")
        raise
    audit(AuditAction.AUTHN, AuditOutcome.SUCCESS, subject=principal.subject)
    return principal


__all__ = [
    "NamedCaller",
    "caller_of",
    "caller_subject",
]
