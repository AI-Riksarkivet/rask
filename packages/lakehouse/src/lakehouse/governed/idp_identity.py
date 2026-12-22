"""The caller an identity provider's token proves: a person, or a client signed in for itself (ADR 0208).

The deployment gives every issuer an idp id, and a token is named under the one its verified `iss` maps to, so two issuers'
people and clients never collide. A token that names nobody is refused 401 and the reason is logged.
"""

import base64
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from lakehouse.governed.machine_identity import ServicePrincipal, client_principal
from lakehouse.governed.oidc import IDToken, OIDCVerifier, RefusedTokenError, TokenFault
from lakehouse.governed.principal import Principal
from lakehouse.governed.settings import ClientMarker, OidcProvider
from lakehouse.lancekit.manifest_wire import encode_varint


if TYPE_CHECKING:
    from lakehouse.process.own_threads import ThreadSet


log = logging.getLogger(__name__)


class FederatedClaims(BaseModel):
    """Dex's `federated_claims`: the connector that authenticated the user, and the id that connector reports."""

    connector_id: str
    user_id: str


class PersonPrincipal(BaseModel):
    """A person an identity provider vouched for, and the claims of the token that proved it."""

    model_config = ConfigDict(frozen=True)

    principal: Principal
    claims: IDToken

    @field_validator("principal")
    @classmethod
    def _a_person(cls, principal: Principal) -> Principal:
        if principal.is_machine:
            raise ValueError(f"{principal.key!r} is a machine, not a person")
        return principal

    @property
    def subject(self) -> str:
        """The principal key authorization checks."""
        return self.principal.key


class SubjectNaming(BaseModel):
    """A person is the issuer's idp id and the first of `claims` their token carries.

    `sub` is unique within its issuer and never reassigned (OpenID Connect Core 1.0 § 2). Another claim is for a provider
    whose `sub` is not the id a grant needs, as Entra's `oid` is.
    """

    model_config = ConfigDict(frozen=True)

    idp_id: str
    claims: tuple[str, ...] = ("sub",)

    def person(self, claims: IDToken) -> Principal:
        """The person `claims` names; `RefusedTokenError` when the token carries none of the subject claims."""
        carried = claims.model_dump()
        subject = next((value for name in self.claims if isinstance(value := carried.get(name), str) and value), None)
        if subject is None:
            log.warning("oidc_token_names_no_subject", extra={"claims": list(self.claims)})
            raise RefusedTokenError("The token names no subject this deployment reads")
        return Principal(idp_id=self.idp_id, subject=subject)


class ConnectorNaming(BaseModel):
    """A person is the idp id their Dex connector maps to and the user id that connector reports.

    For a Dex that brokers several upstream providers. Its `sub` packs the connector's id with the user id, so naming by
    `sub` would give every connector's users one idp id, and a renamed connector would change who they are.
    """

    model_config = ConfigDict(frozen=True)

    connectors: dict[str, str]

    def person(self, claims: IDToken) -> Principal:
        """The person `claims` names; `RefusedTokenError` for no federated claims, or a connector the map does not name."""
        federated = (claims.model_extra or {}).get("federated_claims")
        if federated is None:
            log.warning("oidc_token_names_no_connector", extra={"reason": "no federated_claims: the client did not ask for the federated:id scope"})
            raise RefusedTokenError("The token names no connector: a client asks for the federated:id scope")
        try:
            connector = FederatedClaims.model_validate(federated)
        except ValidationError as exc:
            raise RefusedTokenError("Invalid or expired token") from exc
        idp_id = self.connectors.get(connector.connector_id)
        if idp_id is None:
            log.warning("oidc_connector_unmapped", extra={"connector_id": connector.connector_id[:128]})
            raise RefusedTokenError("The token's connector names no identity provider this deployment knows")
        return Principal(idp_id=idp_id, subject=connector.user_id)


#: The rule a provider names a person by.
type PersonNaming = SubjectNaming | ConnectorNaming

#: Where a marked client's token names its client id, the first carried winning: RFC 9068, OpenID Connect, Entra.
_CLIENT_ID_CLAIMS = ("client_id", "azp", "appid")


def person_naming(provider: OidcProvider) -> PersonNaming:
    """The rule `provider` names a person by."""
    if provider.connectors:
        return ConnectorNaming(connectors=provider.connectors)
    if provider.subject_claims is None:
        return SubjectNaming(idp_id=provider.idp_id)
    return SubjectNaming(idp_id=provider.idp_id, claims=provider.subject_claims)


def _dex_client_subject(client_id: str) -> str:
    """Dex's `sub` for a client signed in for itself: unpadded base64url of the protobuf `IDTokenSubject{user_id = 1}`.

    Its `conn_id` is empty, so protobuf leaves it out, and no configured connector may have an empty id.
    """
    raw = client_id.encode("utf-8")
    return base64.urlsafe_b64encode(b"\x0a" + encode_varint(len(raw)) + raw).rstrip(b"=").decode("ascii")


def _marked_client(claims: IDToken, marker: ClientMarker) -> str | None:
    """The client a token `marker` marks names, `None` when it carries no mark; `RefusedTokenError` when it names none."""
    extra = claims.model_extra or {}
    mark = extra.get(marker.claim)
    if mark is None or (marker.value is not None and mark != marker.value):
        return None
    client_id = next((value for name in _CLIENT_ID_CLAIMS if isinstance(value := extra.get(name), str) and value), None)
    if client_id is None:
        log.warning("oidc_marked_client_names_no_client", extra={"claim": marker.claim})
        raise RefusedTokenError("The token is a client's and names no client")
    return client_id


def _signed_in_client(claims: IDToken) -> str | None:
    """The client whose own token this is, or `None` for anybody else's.

    A token is a client's own when its `sub` equals its `client_id` (RFC 9068 § 2.2) or is Dex's encoding of its `azp`.
    `azp` is never compared with a raw `sub`: every id token issued to a client names it there, so a person who could
    choose their `sub` would sign in as that client.
    """
    extra = claims.model_extra or {}
    client_id, azp = extra.get("client_id"), extra.get("azp")
    if isinstance(client_id, str) and client_id and claims.sub == client_id:
        return client_id
    if isinstance(azp, str) and azp and claims.sub == _dex_client_subject(azp):
        return azp
    return None


class IdpVerifier:
    """Verify a bearer one of the deployment's issuers issued, and name the person or the client it proves."""

    def __init__(self, verifier: OIDCVerifier, providers: Sequence[OidcProvider]) -> None:
        self._verifier = verifier
        self._providers = {provider.issuer.rstrip("/"): provider for provider in providers}
        self._naming = {issuer: person_naming(provider) for issuer, provider in self._providers.items()}

    def refresh(self) -> list[tuple[str, str]]:
        """Fetch every issuer's keys now and report what failed; see `OIDCVerifier.refresh`."""
        return self._verifier.refresh()

    async def refresh_forever(self, threads: ThreadSet) -> None:
        """Fetch every issuer's keys again in the background until cancelled; see `OIDCVerifier.refresh_forever`."""
        await self._verifier.refresh_forever(threads)

    def verify(self, token: str) -> PersonPrincipal | ServicePrincipal:
        """The caller the token proves.

        Raises:
            RefusedTokenError: The token is at fault, or names nobody.
            ProviderUnavailableError: The issuer could not be reached or trusted.
        """
        claims = self._verifier.verify(token)
        issuer = claims.iss.rstrip("/")
        provider = self._providers.get(issuer)
        if provider is None:
            raise RefusedTokenError("Unrecognized token issuer", fault=TokenFault.UNKNOWN_ISSUER)
        client_id = _signed_in_client(claims) if provider.client_marker is None else _marked_client(claims, provider.client_marker)
        try:
            if client_id is not None:
                return ServicePrincipal(principal=client_principal(provider.idp_id, client_id))
            return PersonPrincipal(principal=self._naming[issuer].person(claims), claims=claims)
        except ValidationError as exc:
            raise RefusedTokenError("Invalid or expired token") from exc


__all__ = [
    "ConnectorNaming",
    "FederatedClaims",
    "IdpVerifier",
    "PersonNaming",
    "PersonPrincipal",
    "SubjectNaming",
    "person_naming",
]
