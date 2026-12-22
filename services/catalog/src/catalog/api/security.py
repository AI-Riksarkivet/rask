"""Authentication at the catalog: a person's or client's OIDC bearer, or a service's projected ServiceAccount token.

With OIDC on, a caller without a valid bearer is refused with 401, and with 503 when the verifier the bearer needs was
never built: a broken setup must not open the catalog. With OIDC off every caller is admitted.
"""

from typing import Annotated, overload

from fastapi import Depends

from catalog.api.dependencies import request_settings
from lakehouse.governed.admission import Caller, door_gate
from lakehouse.governed.door_caller import caller_subject
from lakehouse.naming import ANONYMOUS


#: Judges a caller from the headers before the body is read, so nobody without a token makes the catalog buffer one. Any
#: ServiceAccount of the cluster whose token carries the catalog's audience authenticates; its grants decide the rest.
_GATE = door_gate(request_settings)
authenticate = _GATE.authenticate
judge = _GATE.judge

#: The authenticated caller; `None` with OIDC off.
CurrentToken = Annotated[Caller | None, Depends(authenticate)]


@overload
def actor_of(token: Caller) -> str: ...
@overload
def actor_of(token: Caller | None) -> str | None: ...
def actor_of(token: Caller | None) -> str | None:
    """The caller as an event or a record names it, or `None` with OIDC off.

    It is the caller's OpenFGA user, percent-encoded, so an actor can be matched to the grants naming it. The audit trail
    names the caller by `caller_subject`, which is another spelling.
    """
    return token.principal.fga_user if token is not None else None


def record_actor_of(token: Caller | None) -> str:
    """`actor_of`, or `anonymous` with OIDC off, for a record that must always name somebody."""
    return actor_of(token) or ANONYMOUS


async def current_subject(token: CurrentToken) -> str:
    """`caller_subject` of the request's caller, as a dependency."""
    return caller_subject(token)


CurrentSubject = Annotated[str, Depends(current_subject)]
