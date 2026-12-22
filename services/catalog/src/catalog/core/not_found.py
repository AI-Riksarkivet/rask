"""The 404s of objects the spec has no error code for.

Each answers the spec's `NamespaceNotFound` (code 1) and names its kind through its class, which becomes the problem's
`type` and `title` (ADR 0226). Code 4, `TableNotFound`, is kept for tables, because a client dispatches on the code.
"""

from lance_namespace import NamespaceNotFoundError


__all__ = ["LabelNotFoundError", "PrincipalRecordNotFoundError", "ProjectNotFoundError", "RoleNotFoundError", "WarehouseNotFoundError"]


class ProjectNotFoundError(NamespaceNotFoundError):
    """A project that does not exist, or that its caller may not see."""


class WarehouseNotFoundError(NamespaceNotFoundError):
    """A warehouse that does not exist, or that its caller may not see."""


class RoleNotFoundError(NamespaceNotFoundError):
    """A role its project does not hold, or that its caller may not see."""


class LabelNotFoundError(NamespaceNotFoundError):
    """A label its project does not define."""


class PrincipalRecordNotFoundError(NamespaceNotFoundError):
    """A principal with no deletion record: nobody has offboarded it."""
