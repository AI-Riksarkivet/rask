"""What the registries share: whether git declares an object, deletion protection, and the key a listing pages by."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from lance_namespace import NamespaceAlreadyExistsError, PermissionDeniedError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import case
from sqlalchemy.orm import Mapped


#: The value of `managed_by` on an object git declares, whose doors then refuse changes to what git owns. `None` leaves the
#: object to its doors.
GIT: Final = "git"


class NotDeclaredByGitError(NamespaceAlreadyExistsError):
    """A create that declares an object as git's found one made at its own doors. Nothing was changed.

    Only `Claim.ADOPT` takes such an object over, so a declaration that reuses an id by mistake takes nothing.
    """


class Claim(StrEnum):
    """How a create declares its object as git's (ADR 0235)."""

    #: Make it, and refuse if it exists and git does not declare it.
    DECLARE = "declare"
    #: Make it, or take over the one that exists.
    ADOPT = "adopt"


#: What git owns of an object, by its type.
_GIT_OWNS: Final = frozendict(
    {
        "project": "its deletion protection, maintenance policy and existence",
        "warehouse": "its status, deletion protection, delete profile, managed access and existence",
        "role": "its description, who owns it, who is in it and its existence",
    }
)


def declared_in_git(obj: str) -> PermissionDeniedError:
    """The refusal of a door's change to `obj` while git declares it."""
    owned = _GIT_OWNS[obj.partition(":")[0]]
    return PermissionDeniedError(
        f"{obj} is declared in git, which owns {owned}. Change its declaration in git; a door admits only the identity that reconciles it."
    )


def judge_claim(manager: str | None, claim: Claim | None, *, obj: str) -> None:
    """Refuse a create that `obj`, which exists and has `manager` as its `managed_by`, does not allow.

    Raises:
        NotDeclaredByGitError: `claim` does not adopt, and git does not declare the object.
        PermissionDeniedError: No `claim` was given, and git declares the object.
    """
    if claim is None and manager == GIT:
        raise declared_in_git(obj)
    if claim is Claim.DECLARE and manager != GIT:
        raise NotDeclaredByGitError(f"{obj} exists and git does not declare it; nothing was changed. Declare it with `adopt: true` to take it over")


class ProtectionChange(BaseModel):
    """A request to set or clear an object's deletion protection.

    Attributes:
        protected: Set the protection when true, clear it when false.
        by: Who makes the change, as an OpenFGA user, or `anonymous` where no caller was verified.
    """

    model_config = ConfigDict(frozen=True)

    protected: bool
    by: str


def protection_values(change: ProtectionChange, *, protected: Mapped[bool], protected_by: Mapped[str | None]) -> dict[str, Any]:
    """The column values `change` writes. Protecting an object that is already protected keeps who first did."""
    if not change.protected:
        return {"protected": False, "protected_by": None}
    return {"protected": True, "protected_by": case((protected, protected_by), else_=change.by)}


class ListingKey(BaseModel):
    """The row a page of a registry's listing resumes after."""

    model_config = ConfigDict(frozen=True)

    created_at: datetime
    id: str
