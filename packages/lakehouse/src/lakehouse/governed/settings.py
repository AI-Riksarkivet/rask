"""The OIDC and OpenFGA settings, declared once and mixed into each governed service's own settings class.

They are plain classes because a service's settings class is already a `BaseSettings` with its own `model_config`.
"""

from typing import ClassVar, Final, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from lakehouse.governed.fga_resilience import DEFAULT_LIST_DEADLINE_SECONDS
from lakehouse.governed.principal import CLIENT_IDP_SUFFIX, SERVICE_ACCOUNT_IDP, is_machine_idp, require_idp_id


#: The id of the estate's own warehouse, which has no registry record.
ESTATE_WAREHOUSE: Final = "lance_catalog"


class FgaSettings:
    """How to reach OpenFGA. Mix in alone for a service that authorizes only as itself."""

    fga_enabled: bool = Field(default=False, alias="RASK_FGA_ENABLED")
    fga_api_url: str = Field(default="http://openfga:8080", alias="RASK_FGA_API_URL")
    fga_store_id: str | None = Field(default=None, alias="RASK_FGA_STORE_ID")
    fga_timeout_seconds: float = Field(default=5.0, ge=0.1, alias="RASK_FGA_TIMEOUT_SECONDS")
    #: The deadline OpenFGA runs ListObjects and ListUsers with (`OPENFGA_LIST_OBJECTS_DEADLINE`, `OPENFGA_LIST_USERS_DEADLINE`).
    #: Past it the server (v1.18.3) answers a partial list with no sign of it, so an answer that took this long is not
    #: trusted as a whole one.
    fga_list_deadline_seconds: float = Field(default=DEFAULT_LIST_DEADLINE_SECONDS, gt=0, alias="RASK_FGA_LIST_DEADLINE_SECONDS")
    #: This pod's projected token for OpenFGA, read on every request. Unset sends no credential.
    fga_token_file: str | None = Field(default=None, alias="RASK_FGA_TOKEN_FILE")
    #: The object an estate-wide privilege is checked on. Not a setting: every estate grant is held on it, so another name
    #: would leave the estate without its administrators.
    fga_root_object: ClassVar[str] = "estate:rask"
    #: The id of the estate's own warehouse: the first segment of every name served from the estate's own root. Not a
    #: setting: every such table's name begins with it.
    estate_warehouse: ClassVar[str] = ESTATE_WAREHOUSE
    #: The estate's own warehouse as OpenFGA's object: the parent of every namespace directly beneath that root. It cannot
    #: be the estate object above, since the model lets only a warehouse or a namespace be a namespace's parent.
    fga_default_warehouse_object: ClassVar[str] = f"warehouse:{ESTATE_WAREHOUSE}"


def _require_a_persons_idp_id(setting: str, idp_id: str) -> None:
    """`ValueError` naming `setting` when `idp_id` is a machine's or outside the idp-id grammar."""
    if is_machine_idp(idp_id):
        raise ValueError(f"{setting} {idp_id!r}, a machine identity's idp id")
    try:
        require_idp_id(idp_id)
    except ValueError as exc:
        raise ValueError(f"{setting} an idp id no principal can carry: {exc}") from exc


_CLAIMS_EVERY_TOKEN_CARRIES = frozenset({"iss", "sub", "aud", "exp", "iat"})


class ClientMarker(BaseModel):
    """The claim an issuer marks a client's own token with, and the value it must hold (any, when unset)."""

    model_config = ConfigDict(frozen=True)

    claim: str = Field(min_length=1)
    value: str | None = None

    @model_validator(mode="after")
    def _marks_something(self) -> Self:
        if self.claim in _CLAIMS_EVERY_TOKEN_CARRIES:
            raise ValueError(f"the client marker names {self.claim!r}, a claim every token carries, so it marks nothing")
        return self


class OidcProvider(BaseModel):
    """One issuer a person or a client signs in at, and the rule its tokens are named by.

    `OidcSettings` documents each field on the setting it is filled from.
    """

    model_config = ConfigDict(frozen=True)

    issuer: str = Field(min_length=1)
    idp_id: str
    discovery_url: str | None = None
    subject_claims: tuple[str, ...] | None = None
    connectors: dict[str, str] = Field(default_factory=dict)
    client_marker: ClientMarker | None = None

    @model_validator(mode="after")
    def _one_rule(self) -> Self:
        """One rule names a person, under idp ids a person may carry."""
        if self.subject_claims is not None:
            if self.connectors:
                raise ValueError("subject claims are never read beside a Dex connector map, which reports its user id in federated_claims")
            if not self.subject_claims or not all(claim.strip() for claim in self.subject_claims):
                raise ValueError("the subject claims name no claim, or an empty one")
        if "" in self.connectors:
            raise ValueError("the connector map names an empty connector id")
        _require_a_persons_idp_id("the idp id is", self.idp_id)
        for connector, idp_id in self.connectors.items():
            _require_a_persons_idp_id(f"the connector map maps {connector!r} to", idp_id)
        return self

    @property
    def idp_ids(self) -> frozenset[str]:
        """Every idp id this issuer's people and clients are named under, which no other issuer may name."""
        return frozenset({self.idp_id, f"{self.idp_id}{CLIENT_IDP_SUFFIX}", *self.connectors.values()})


class OidcSettings:
    """Which issuers' tokens a service accepts, and how each one names a caller."""

    oidc_enabled: bool = Field(default=False, alias="RASK_OIDC_ENABLED")
    oidc_issuer: str | None = Field(default=None, alias="RASK_OIDC_ISSUER")
    oidc_audience: str | None = Field(default=None, alias="RASK_OIDC_AUDIENCE")
    #: Where the issuer's documents are fetched from when the cluster cannot reach its public URL. Tokens are still judged
    #: against `oidc_issuer`.
    oidc_discovery_url: str | None = Field(default=None, alias="RASK_OIDC_DISCOVERY_URL")
    oidc_allow_insecure: bool = Field(default=False, alias="RASK_OIDC_ALLOW_INSECURE")
    #: The idp id of the issuer's people and clients, required with OIDC: with `corp`, the person `s` is `corp~s` and the
    #: client `etl` signed in for itself is `corp-client~etl`. Beside `oidc_connectors` it names the clients alone.
    oidc_idp_id: str | None = Field(default=None, alias="RASK_OIDC_IDP_ID")
    #: The claims a person's subject is read from, the first the token carries winning; unset is `sub` alone. For a
    #: provider whose `sub` is not the id a grant needs, as with Entra's `oid`. Refused beside `oidc_connectors`.
    oidc_subject_claims: list[str] | None = Field(default=None, alias="RASK_OIDC_SUBJECT_CLAIMS")
    #: For a Dex that brokers several providers, the idp id of each connector's users, by connector id: with
    #: `{"local": "dex"}`, user `u` of connector `local` is `dex~u`. A connector absent here authenticates nobody. For a
    #: renamed connector, add its new id under the same idp id, so its users keep their grants.
    oidc_connectors: dict[str, str] = Field(default_factory=dict, alias="RASK_OIDC_CONNECTORS")
    #: How the issuer marks a client's own token when its `sub` is not the client's id: `{"claim": "client_id"}` for
    #: Keycloak, `{"claim": "idtyp", "value": "app"}` for Entra. Unset, `sub` decides.
    oidc_client_marker: ClientMarker | None = Field(default=None, alias="RASK_OIDC_CLIENT_MARKER")
    #: Further issuers beside `oidc_issuer`, each with idp ids of its own.
    oidc_providers: list[OidcProvider] = Field(default_factory=list, alias="RASK_OIDC_PROVIDERS")
    #: Declares that a service with OIDC off is meant to be open. It turns nothing off by itself; without it such a
    #: service refuses to start (`assert_authentication_configured`).
    insecure_allow_unauthenticated: bool = Field(default=False, alias="RASK_INSECURE_ALLOW_UNAUTHENTICATED")
    #: The cluster's ServiceAccount issuer. Unset, the door admits no service.
    sa_issuer: str | None = Field(default=None, alias="RASK_SA_ISSUER")
    sa_audience: str | None = Field(default=None, alias="RASK_SA_AUDIENCE")
    #: The bearer and the CA for fetching that issuer's keys, where the API server demands them.
    sa_fetch_token_file: str | None = Field(default=None, alias="RASK_SA_FETCH_TOKEN_FILE")
    sa_ca_file: str | None = Field(default=None, alias="RASK_SA_CA_FILE")
    #: The longest lifetime (`exp - iat`) a ServiceAccount token may have been minted with. A token verified offline stays
    #: good after its pod and account are deleted, and this bounds for how long.
    sa_max_token_seconds: int = Field(default=3600, gt=0, alias="RASK_SA_MAX_TOKEN_SECONDS")

    @model_validator(mode="after")
    def _validate_service_accounts(self) -> Self:
        """A ServiceAccount issuer needs an audience, HTTPS, and an address no person's issuer shares."""
        if self.sa_issuer and not self.sa_audience:
            raise ValueError("RASK_SA_AUDIENCE is required with RASK_SA_ISSUER")
        if self.sa_issuer and not self.sa_issuer.startswith("https://"):
            raise ValueError("RASK_SA_ISSUER must use HTTPS")
        # A door picks the verifier by the bearer's `iss`, this issuer first, so a shared one would take every person's.
        if self.sa_issuer and any(provider.issuer.rstrip("/") == self.sa_issuer.rstrip("/") for provider in self.oidc_person_providers):
            raise ValueError("RASK_SA_ISSUER and a person's issuer name one issuer: its tokens would be routed as service accounts' and never as a person's")
        return self

    @property
    def oidc_person_providers(self) -> list[OidcProvider]:
        """Every issuer a person or a client signs in at: `oidc_issuer`, then `oidc_providers`. Empty with OIDC off."""
        if not (self.oidc_enabled and self.oidc_issuer and self.oidc_idp_id):
            return []
        try:
            primary = OidcProvider(
                issuer=self.oidc_issuer,
                idp_id=self.oidc_idp_id,
                discovery_url=self.oidc_discovery_url,
                subject_claims=None if self.oidc_subject_claims is None else tuple(self.oidc_subject_claims),
                connectors=self.oidc_connectors,
                client_marker=self.oidc_client_marker,
            )
        except ValidationError as exc:
            refusals = "; ".join(str(error["msg"]).removeprefix("Value error, ") for error in exc.errors())
            raise ValueError(f"RASK_OIDC_ISSUER's settings are refused: {refusals}") from None
        return [primary, *self.oidc_providers]

    @property
    def named_idp_ids(self) -> frozenset[str]:
        """Every idp id a caller of this deployment can sign in under, ServiceAccounts' included when their issuer is set."""
        named = {idp_id for provider in self.oidc_person_providers for idp_id in provider.idp_ids}
        if self.sa_issuer:
            named.add(SERVICE_ACCOUNT_IDP)
        return frozenset(named)

    @model_validator(mode="after")
    def _validate_person_naming(self) -> Self:
        """Each issuer is named once, over HTTPS, and names its callers under idp ids of its own."""
        if not self.oidc_enabled:
            return self
        if not self.oidc_idp_id:
            raise ValueError("RASK_OIDC_IDP_ID is required when OIDC is enabled: it names the issuer's people, or under RASK_OIDC_CONNECTORS its clients")
        claimed: dict[str, str] = {}
        issuers: set[str] = set()
        for provider in self.oidc_person_providers:
            issuer = provider.issuer.rstrip("/")
            if issuer in issuers:
                raise ValueError(f"{issuer} is named as an issuer twice: one token would be named by two rules")
            issuers.add(issuer)
            for idp_id in provider.idp_ids:
                if claimed.setdefault(idp_id, issuer) != issuer:
                    raise ValueError(f"the idp id {idp_id!r} is named by {claimed[idp_id]} and {issuer}: their people would share one namespace")
            if not self.oidc_allow_insecure and not issuer.startswith("https://"):
                raise ValueError(f"the issuer {issuer} must use HTTPS (set RASK_OIDC_ALLOW_INSECURE=true for a dev IdP)")
        return self

    @model_validator(mode="after")
    def _validate_oidc(self) -> Self:
        if self.oidc_enabled and not (self.oidc_issuer and self.oidc_audience):
            raise ValueError("RASK_OIDC_ISSUER and RASK_OIDC_AUDIENCE are required when OIDC is enabled")
        return self


class GovernedAuthSettings(OidcSettings, FgaSettings):
    """Both halves, for a service whose doors authorize their callers: OpenFGA may be on only with OIDC on."""

    @model_validator(mode="after")
    def _authorization_requires_authentication(self) -> Self:
        if self.fga_enabled and not self.oidc_enabled:
            raise ValueError("RASK_OIDC_ENABLED is required when RASK_FGA_ENABLED is set (authz needs a verified subject)")
        return self


def assert_authentication_configured(*, oidc_enabled: bool, insecure_allow_unauthenticated: bool) -> None:
    """Refuse to start a service that would authenticate nobody, unless its operator declared that it is meant.

    OIDC is off by default, so a service started outside the chart would otherwise open every route unnoticed.

    Raises:
        RuntimeError: Neither is set.
    """
    if oidc_enabled or insecure_allow_unauthenticated:
        return
    raise RuntimeError(
        "this service would start with NO authentication: RASK_OIDC_ENABLED is off and nothing "
        "acknowledged it, so every route would serve any caller that can reach the port. Set "
        "RASK_OIDC_ENABLED=true (with RASK_OIDC_ISSUER + RASK_OIDC_AUDIENCE), or set "
        "RASK_INSECURE_ALLOW_UNAUTHENTICATED=true to declare that an open service is what you meant."
    )


__all__ = [
    "ClientMarker",
    "FgaSettings",
    "GovernedAuthSettings",
    "OidcProvider",
    "OidcSettings",
    "assert_authentication_configured",
]
