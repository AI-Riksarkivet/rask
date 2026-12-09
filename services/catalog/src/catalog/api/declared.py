"""Who makes a control-plane change, and the lock git holds on what it declares (ADR 0206, ADR 0235).

A project, a warehouse or a role is made and changed by a signed-in caller at a door: a person, or the declaring
identity, the rask operator, which reconciles the lakehouse resources a cluster holds from git. Each change names
whoever made it as its :class:`Author`; the catalog's converge of the estate's own grants
(``catalog.api.declaration_converge``) is the one change no caller makes. A record git declares carries
``managed_by: git``, and a door asked to change what git declares of it refuses anyone but the declaring identity, so
the estate is what git says.
"""

from collections.abc import Awaitable, Callable
from typing import Final

from pydantic import BaseModel, ConfigDict

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContext
from catalog.api.security import Caller, actor_of
from catalog.services.registries import GIT, declared_in_git
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


class Author(BaseModel):
    """Who a control-plane change is made by."""

    model_config = ConfigDict(frozen=True)

    #: The writer recorded on a tuple it writes and on a record it creates.
    subject: str
    #: The actor its control events and records name: a caller's OpenFGA user (`catalog.api.security.actor_of`).
    actor: str


#: The catalog converging the estate's own grants git declares: no caller at a door.
DECLARATION: Final = Author(subject="system:declaration", actor="system:declaration")


def author_of(token: Caller | None) -> Author | None:
    """The author a signed-in caller is, or ``None`` on a stack that authenticates nobody."""
    return None if token is None else Author(subject=token.subject, actor=actor_of(token))


async def declares(context: AuthzContext, *, verb: str) -> bool:
    """Whether the caller is the declaring identity for the kind of object ``verb`` names (ADR 0235): the holder of that
    verb on the estate root, which only the account git names as the estate's ``operator`` is. Audited either way.

    Nobody is the declaring identity where authorization is off: a caller no token names holds nothing by name.

    Raises:
        ServiceUnavailableError: FGA is on and unwired, or OpenFGA could not decide.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    if (authz := decisions.authorization(context)) is None:
        return False
    root = context.settings.fga_root_object
    allowed = await decisions.check_recording_outage(authz.client, user=authz.subject, relation=verb, obj=root)
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW if allowed else AuditOutcome.DENY, relation=verb, subject=authz.subject, resource=root)
    return allowed


async def admit_change(context: AuthzContext, *, manager: str | None, obj: str, verb: str, at_its_door: Callable[[], Awaitable[None]]) -> None:
    """Admit a change to ``obj``, whose record says ``manager`` owns its declaration: the declaring identity's where git
    declares it, and otherwise whoever ``at_its_door`` admits, the object's own gate.

    The declaring identity changes only what git declares, so an object made at its doors stays with them. A caller its
    own door would admit to an object git declares is told that git owns it; one that door refuses is answered as it
    answers, so the lock tells nobody more than the door did.

    Raises:
        PermissionDeniedError: Git declares ``obj`` and the caller is not the declaring identity.
    """
    if manager == GIT and await declares(context, verb=verb):
        return
    await at_its_door()
    refuse_what_git_declares(manager, obj=obj, token=context.token)


def refuse_what_git_declares(manager: str | None, *, obj: str, token: Caller | None) -> None:
    """Refuse a door's change to ``obj`` while git declares it, audited as a denial.

    Asked after the door's own authorization, so only a caller who could otherwise make the change learns that git
    owns it. Grants, namespaces and tables beneath the object stay with their doors.

    Raises:
        PermissionDeniedError: ``manager``, who the object's record says owns its declaration, is git.
    """
    if manager != GIT:
        return
    subject = caller_subject(token)
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject=subject, resource=obj, reason="managed_by_git")
    raise declared_in_git(obj)
