"""A verified caller, for a test that calls a handler or a dependency directly, with no signed token."""

from typing import Any

from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.oidc import IDToken
from lakehouse.governed.principal import Principal


def person(name: str = "alice", **claims: Any) -> PersonPrincipal:  # noqa: ANN401 — any claim a token carries, validated by IDToken
    """The principal `dex~<name>`, its token holding `claims` over the ones every verified token carries."""
    token = IDToken.model_validate({"iss": "https://dex.example", "sub": name, "aud": "lance", "exp": 1, "iat": 1, **claims})
    return PersonPrincipal(principal=Principal(idp_id="dex", subject=name), claims=token)
