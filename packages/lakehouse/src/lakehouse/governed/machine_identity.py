"""Machine callers: verifying a service's projected ServiceAccount token at a door, and reading this pod's own.

An account in any namespace authenticates; what it may do is OpenFGA's to say, and an account with no tuple is refused
there.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Self

import jwt
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, field_validator

from lakehouse.governed.oidc import OIDCVerifier, RefusedTokenError, claimed_issuer
from lakehouse.governed.principal import CLIENT_IDP_SUFFIX, SERVICE_ACCOUNT_IDP, Principal
from lakehouse.governed.projected_token import EmptyTokenFileError, read_token_file


if TYPE_CHECKING:
    from lakehouse.process.own_threads import ThreadSet


log = logging.getLogger(__name__)

#: What the Kubernetes API server puts before every ServiceAccount's `<ns>:<sa>`.
_ACCOUNT_PREFIX = "system:serviceaccount:"


def service_account_principal(account: str) -> Principal:
    """The principal of the ServiceAccount whose full username is `account`.

    Raises:
        RefusedTokenError: `account` is not the full username of a ServiceAccount.
    """
    namespace, _, name = account.removeprefix(_ACCOUNT_PREFIX).partition(":")
    if not account.startswith(_ACCOUNT_PREFIX) or not namespace or not name or ":" in name:
        raise RefusedTokenError
    return Principal(idp_id=SERVICE_ACCOUNT_IDP, subject=account)


def client_principal(idp_id: str, client_id: str) -> Principal:
    """The principal of a client signed in for itself at the issuer named `idp_id`: `<idp_id>-client~<client id>`."""
    return Principal(idp_id=f"{idp_id}{CLIENT_IDP_SUFFIX}", subject=client_id)


class ServicePrincipal(BaseModel):
    """A machine caller: a ServiceAccount the cluster vouched for, or a client an identity provider vouched for."""

    model_config = ConfigDict(frozen=True)

    principal: Principal

    @field_validator("principal")
    @classmethod
    def _a_machine(cls, principal: Principal) -> Principal:
        if not principal.is_machine:
            raise ValueError(f"{principal.key!r} is a person, not a machine")
        return principal

    @classmethod
    def for_account(cls, account: str) -> Self:
        """The ServiceAccount `account` names; `RefusedTokenError` for a username that names none."""
        return cls(principal=service_account_principal(account))

    @property
    def subject(self) -> str:
        """The principal key authorization checks."""
        return self.principal.key


class ServiceAccountVerifier:
    """Verify one door's projected ServiceAccount tokens offline, against the cluster issuer's keys.

    Nothing offline tells that a token's account was deleted, so a token minted for longer than `max_lifetime` seconds is
    refused, however little of it is left: a deleted account's token works for at most that long.
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        *,
        cache_ttl: int,
        leeway: int,
        fetch_token_file: str | None,
        ca_file: str | None,
        max_lifetime: int,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self._max_lifetime = max_lifetime
        self._oidc = OIDCVerifier(self.issuer, audience, cache_ttl, leeway=leeway, fetch_token_file=fetch_token_file, ca_file=ca_file)

    def issued(self, token: str) -> bool:
        """Whether the token claims this issuer. The claim is unverified: it only picks the verifier."""
        try:
            return claimed_issuer(token) == self.issuer
        except jwt.PyJWTError:
            return False

    def refresh(self) -> list[tuple[str, str]]:
        """Fetch the issuer's keys now and report what failed; see `OIDCVerifier.refresh`."""
        return self._oidc.refresh()

    async def refresh_forever(self, threads: ThreadSet) -> None:
        """Fetch the issuer's keys again in the background until cancelled; see `OIDCVerifier.refresh_forever`."""
        await self._oidc.refresh_forever(threads)

    def verify(self, token: str) -> ServicePrincipal:
        """The principal the token proves.

        Raises:
            RefusedTokenError: The token is at fault.
            ProviderUnavailableError: The issuer could not be reached or trusted.
        """
        claims = self._oidc.verify(token)
        if (lifetime := claims.exp - claims.iat) > self._max_lifetime:
            # The caller reads what every refused token reads; the log names the account and the excess.
            log.warning("service_account_token_minted_too_long", extra={"account": claims.sub, "lifetime_seconds": lifetime, "max_seconds": self._max_lifetime})
            raise RefusedTokenError
        return ServicePrincipal.for_account(claims.sub)


class IdentityTokenUnavailableError(ServiceUnavailableError):
    """This pod's projected identity token could not be read, so the call was not sent."""


def read_identity_token(path: str | Path) -> str:
    """This pod's projected identity token, read now. Call it for every request: the kubelet rotates the file.

    Raises:
        IdentityTokenUnavailableError: The file is missing, empty or unreadable.
    """
    try:
        return read_token_file(path)
    except EmptyTokenFileError as exc:
        raise IdentityTokenUnavailableError(f"the identity token at {path} is empty") from exc
    except (OSError, UnicodeError) as exc:
        raise IdentityTokenUnavailableError(f"the identity token at {path} could not be read") from exc


def identity_bearer(path: str | Path) -> dict[str, str]:
    """The `Authorization` header carrying this pod's identity token, read now as `read_identity_token` reads it."""
    return {"Authorization": f"Bearer {read_identity_token(path)}"}


__all__ = [
    "IdentityTokenUnavailableError",
    "ServiceAccountVerifier",
    "ServicePrincipal",
    "client_principal",
    "identity_bearer",
    "read_identity_token",
    "service_account_principal",
]
