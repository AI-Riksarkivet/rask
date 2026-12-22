"""Who a verified caller is: `<idp-id>~<subject>`, the key every grant and attribution names (ADR 0159).

The idp id names what vouched for the caller, so two providers' subjects never collide. It is `kubernetes` for a cluster
ServiceAccount (`system:serviceaccount:<ns>:<sa>`), `<idp id>-client` for a client signed in for itself at the issuer
`<idp id>`, and otherwise the name the deployment gives an issuer or a Dex connector. The first two are machines.
"""

import re
import unicodedata
from typing import Annotated, Final, Self
from urllib.parse import quote

from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator


SEPARATOR: Final = "~"
#: The idp id of the cluster's ServiceAccount issuer. No other issuer or connector may be given it.
SERVICE_ACCOUNT_IDP: Final = "kubernetes"
#: What ends the idp id of an issuer's clients. No person's idp id may end with it, or a client id and a person's subject
#: could name one principal.
CLIENT_IDP_SUFFIX: Final = "-client"
#: Holds no `~`, so the first `~` of a key ends its idp id and the subject may carry any other character.
_IDP_ID: Final = re.compile(r"[a-z0-9-]+")
#: OpenFGA's limit on a tuple's `user` (openfga.proto, v1.18.3). A longer principal is refused when it forms, so nobody is
#: authenticated and then refused at their first check.
FGA_USER_MAX_BYTES: Final = 512


def is_machine_idp(idp_id: str) -> bool:
    """Whether `idp_id`'s principals are machines: the cluster's ServiceAccounts, or an issuer's signed-in clients."""
    return idp_id == SERVICE_ACCOUNT_IDP or idp_id.endswith(CLIENT_IDP_SUFFIX)


def require_idp_id(idp_id: str) -> str:
    """`idp_id` as given. `ValueError` for one outside lower-case letters, digits and `-`."""
    if not _IDP_ID.fullmatch(idp_id):
        raise ValueError(f"the idp id {idp_id!r} is not lower-case letters, digits and '-'")
    return idp_id


class Principal(BaseModel):
    """An identity provider's id and the subject it vouched for."""

    model_config = ConfigDict(frozen=True)

    idp_id: Annotated[str, AfterValidator(require_idp_id)]
    subject: str

    @model_validator(mode="after")
    def _well_formed(self) -> Self:
        if not self.subject.strip():
            raise ValueError("a principal's subject is empty")
        if any(unicodedata.category(char) == "Cc" for char in self.subject):
            raise ValueError("a principal's subject carries a control character")
        if len(self.fga_user) > FGA_USER_MAX_BYTES:
            raise ValueError(f"a principal's OpenFGA user is longer than {FGA_USER_MAX_BYTES} bytes")
        return self

    @classmethod
    def parse(cls, key: str) -> Self:
        """The principal `key` names. `ValueError` for a key naming no identity provider, or one that is not well formed."""
        idp_id, separator, subject = key.partition(SEPARATOR)
        if not separator:
            raise ValueError(f"{key!r} names no identity provider: a principal is '<idp-id>{SEPARATOR}<subject>'")
        return cls(idp_id=idp_id, subject=subject)

    @property
    def key(self) -> str:
        """`<idp-id>~<subject>`."""
        return f"{self.idp_id}{SEPARATOR}{self.subject}"

    @property
    def fga_user(self) -> str:
        """The OpenFGA user this principal is: `user:` and the percent-encoded key.

        OpenFGA refuses a user id with whitespace or a second `:`, and reads one with a `#` as a userset, which would name
        a group of others. Encoded, any subject is stored as the one user it is.
        """
        return f"user:{quote(self.key, safe='')}"

    @property
    def is_service(self) -> bool:
        """Whether it is a cluster ServiceAccount."""
        return self.idp_id == SERVICE_ACCOUNT_IDP

    @property
    def is_machine(self) -> bool:
        """Whether it is a ServiceAccount or an identity provider's client."""
        return is_machine_idp(self.idp_id)


def is_principal(value: str) -> bool:
    """Whether `value` is a well-formed principal key."""
    try:
        Principal.parse(value)
    except ValueError:
        return False
    return True


def _principal_key(key: str) -> str:
    return Principal.parse(key).key


#: A field that must name a principal. A bare name is refused when it is read, since no token can prove it.
type PrincipalKey = Annotated[str, AfterValidator(_principal_key)]


__all__ = [
    "CLIENT_IDP_SUFFIX",
    "FGA_USER_MAX_BYTES",
    "SEPARATOR",
    "SERVICE_ACCOUNT_IDP",
    "Principal",
    "PrincipalKey",
    "is_machine_idp",
    "is_principal",
    "require_idp_id",
]
