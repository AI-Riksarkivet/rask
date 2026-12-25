"""Who made a change to a project, a warehouse or a role, and who may read or change one that git declares.

Only the declaring identity, the account that applies git's declaration, may change what is marked `managed_by: git`
(ADR 0235). It may read it too, beside everybody with a right of their own.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContext
from catalog.api.security import Caller, actor_of
from catalog.services.registries import GIT, declared_in_git
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


#: What makes a caller the declaring identity for a project, and for a warehouse, asked on the estate root.
DECLARES_PROJECTS: Final = "can_declare_projects"
DECLARES_WAREHOUSES: Final = "can_declare_warehouses"


class Author(BaseModel):
    """Who made a change."""

    model_config = ConfigDict(frozen=True)

    #: The name recorded on the tuples and records it writes.
    subject: str
    #: The OpenFGA user its control events name.
    actor: str


#: The author of what `declaration_converge` changes, where there is no caller.
DECLARATION: Final = Author(subject="system:declaration", actor="system:declaration")


def author_of(token: Caller | None) -> Author | None:
    """The signed-in caller as an author, or `None` where authentication is off."""
    return None if token is None else Author(subject=token.subject, actor=actor_of(token))


async def declares(context: AuthzContext, *, verb: str) -> bool:
    """Whether the caller is the declaring identity: whether it holds `verb` on the estate root. Audited when it does.

    A "no" sends the request on to the endpoint's own check, so it is no refusal. Where it is one, the caller of this
    function audits it. With authorization off, nobody is the declaring identity.

    Raises:
        ServiceUnavailableError: OpenFGA has no client here, or could not decide.
        UnauthenticatedError: Authorization is on and nobody is signed in.
    """
    if (authz := decisions.authorization(context)) is None:
        return False
    root = context.settings.fga_root_object
    allowed = await decisions.check_recording_outage(authz.client, user=authz.subject, relation=verb, obj=root)
    if allowed:
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=verb, subject=authz.subject, resource=root)
    return allowed


class _Managed(Protocol):
    """The record of an object that git may declare."""

    @property
    def managed_by(self) -> str | None: ...


async def admit_read(
    context: AuthzContext, *, obj: str, doors: Sequence[decisions.Right], verb: str, standing: Callable[[], Awaitable[_Managed | None]]
) -> None:
    """Let a read of `obj` through, or refuse it. Everybody may read where authorization is off.

    The refusal is audited last, once nothing admits the caller: the declaring identity holds none of `doors`, and its
    reads are no refusals.

    Args:
        context: The request's authorization context.
        obj: The object, as OpenFGA names it.
        doors: The rights the endpoint asks, any of which admits the caller.
        verb: The permission on the estate root that makes a caller the declaring identity for this kind of object.
        standing: Reads the object's record, `None` when there is none. It is asked only for a caller who holds none of
            `doors`, so a reader who holds one is not refused when the record cannot be read.

    Raises:
        PermissionDeniedError: The caller holds none of `doors`, and the object is not one that git declares or the caller
            is not the declaring identity. It names `doors` alone, and not that git declares the object.
        ServiceUnavailableError: OpenFGA has no client here, or could not decide, or the record could not be read.
        UnauthenticatedError: Authorization is on and nobody is signed in.
    """
    if (authz := decisions.authorization(context)) is None or await decisions.holds_any(authz.client, user=authz.subject, doors=doors):
        return
    record = await standing()
    if record is not None and record.managed_by == GIT and await declares(context, verb=verb):
        return
    raise decisions.refusal_of_any(user=authz.subject, doors=doors, about=obj)


async def admit_change(context: AuthzContext, *, manager: str | None, obj: str, verb: str, at_its_door: Callable[[], Awaitable[None]]) -> None:
    """Let a change to `obj` through, or refuse it.

    Being the declaring identity gives no right to change an object git does not declare.

    Args:
        context: The request's authorization context.
        manager: The `managed_by` of the object's record.
        obj: The object, as OpenFGA names it.
        verb: The permission on the estate root that makes a caller the declaring identity for this kind of object.
        at_its_door: The endpoint's own check, which raises to refuse. It runs before the caller is told that git owns
            the object, so that a caller without the right does not learn it.

    Raises:
        PermissionDeniedError: Git declares `obj` and the caller is not the declaring identity.
    """
    if manager == GIT and await declares(context, verb=verb):
        return
    await at_its_door()
    refuse_what_git_declares(manager, obj=obj, token=context.token)


def refuse_what_git_declares(manager: str | None, *, obj: str, token: Caller | None) -> None:
    """Refuse a change to `obj` where git declares it, audited as a denial.

    Call it after the endpoint's own authorization: only a caller who could otherwise make the change may learn that git
    owns the object.

    Raises:
        PermissionDeniedError: `manager`, the `managed_by` of the object's record, is git.
    """
    if manager != GIT:
        return
    subject = caller_subject(token)
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject=subject, resource=obj, reason="managed_by_git")
    raise declared_in_git(obj)
