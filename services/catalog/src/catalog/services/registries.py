"""What the project and warehouse registries share, as their rows keep it: the declaration's mark and the key their
listings page by, and a change to deletion protection, which a table's and a namespace's rows keep too (ADR 0230, ADR
0206)."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from lance_namespace import NamespaceAlreadyExistsError, PermissionDeniedError
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import case
from sqlalchemy.orm import Mapped

from catalog.core.pagination import refuse_nul


#: The one value of a row's ``managed_by``: git declares it, so its doors refuse a change to what the declaration owns
#: ([[XC-213]]). ``None`` leaves it to its doors.
GIT: Final = "git"


class NotDeclaredByGitError(NamespaceAlreadyExistsError):
    """A create that declares its object as git's found one that stands and git does not declare (ADR 0235).

    Nothing was changed: an object made at its doors becomes git's only when the create says ``adopt``, so a
    declaration that reuses an id by mistake takes nothing over.
    """


class Claim(StrEnum):
    """How a create declares its object as git's (ADR 0235)."""

    #: Make it as git's; one that stands and git does not declare is left as it stood.
    DECLARE = "declare"
    #: Make it as git's, or take over one that stands and git does not declare.
    ADOPT = "adopt"


#: What git owns of an object it declares, by the object's type; a type not named here is a project or a warehouse.
_GIT_OWNS: Final = frozendict({"role": "who is in it and its existence"})


def declared_in_git(obj: str) -> PermissionDeniedError:
    """The refusal of a door's change to ``obj`` while git declares it."""
    owned = _GIT_OWNS.get(obj.partition(":")[0], "its status, deletion protection, delete profile and existence")
    return PermissionDeniedError(
        f"{obj} is declared in git, which owns {owned}. Change its declaration in git; a door admits only the identity that reconciles it."
    )


def judge_claim(manager: str | None, claim: Claim | None, *, obj: str) -> None:
    """Refuse a create whose ``claim`` the standing ``obj`` does not admit, ``manager`` being who its record says owns
    its declaration, before anything of it is written.

    Raises:
        NotDeclaredByGitError: ``claim`` declares without adopting, and git does not declare the object.
        PermissionDeniedError: No ``claim``, and git declares the object.
    """
    if claim is None and manager == GIT:
        raise declared_in_git(obj)
    if claim is Claim.DECLARE and manager != GIT:
        raise NotDeclaredByGitError(f"{obj} exists and git does not declare it; nothing was changed. Declare it with `adopt: true` to take it over")


class ProtectionChange(BaseModel):
    """A request to arm or clear the deletion protection of a project, a warehouse, a namespace or a table ([[LH-548]],
    [[LH-549]], ADR 0230 §1).

    Attributes:
        protected: Arm the protection when true, clear it when false.
        by: Who makes the change, the OpenFGA user they are (``system:declaration`` for the declaration, ``anonymous``
            where no caller was verified), kept as ``protected_by`` when it arms.
    """

    model_config = ConfigDict(frozen=True)

    protected: bool
    by: str


def protection_values(change: ProtectionChange, *, protected: Mapped[bool], protected_by: Mapped[str | None]) -> dict[str, Any]:
    """The column values ``change`` writes on a row whose protection columns are ``protected`` and ``protected_by``.

    Arming an armed row keeps who armed it, so a declaration applied again on every reconcile writes nothing new; clearing
    removes both, as on a row never armed.
    """
    if not change.protected:
        return {"protected": False, "protected_by": None}
    return {"protected": True, "protected_by": case((protected, protected_by), else_=change.by)}


class ListingKey(BaseModel):
    """Where a registry's listing resumes: after the row created at ``created_at`` with id ``id``, its keyset order."""

    model_config = ConfigDict(frozen=True)

    created_at: datetime
    id: str

    @field_validator("id")
    @classmethod
    def _holds_no_nul(cls, value: str) -> str:
        return refuse_nul(value)
