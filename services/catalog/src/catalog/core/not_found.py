"""The refusals of a project, a warehouse or a role nobody may find, each a rask class of the spec's error whose code it
answers (ADR 0226 §2).

The spec's error codes name namespaces and tables only (`lance_docs/ns_catalog/spec.yaml` ErrorResponse), and a client
dispatches on the code, then on the ``type`` the envelope derives from the class name. Each of these answers
``NamespaceNotFound`` (404, code 1): a warehouse is the first level of every namespace's name ([[LH-593]], ADR 0206), and
the catalog already answers a project and a role in the namespace's vocabulary for their other refusals (an id taken
is ``NamespaceAlreadyExists``, code 2; a container still holding something is ``NamespaceNotEmpty``, code 3), so the
missing one answers code 1 beside them, never ``TableNotFound``'s code 4. A label definition and a principal's deletion
record answer code 1 for the same reason: code 4 tells a client a table is missing, and every object the catalog keeps
beside the spec's tables answers code 1, so a client reads code 4 as a table and nothing else. Its own class names the
kind in ``title`` and ``type``.
"""

from lance_namespace import NamespaceNotFoundError


__all__ = ["LabelNotFoundError", "PrincipalRecordNotFoundError", "ProjectNotFoundError", "RoleNotFoundError", "WarehouseNotFoundError"]


class ProjectNotFoundError(NamespaceNotFoundError):
    """A project the registry does not hold, or one its caller may not see: code 1, the container code the project's
    other refusals answer in (2 for an id taken, 3 while it holds a warehouse)."""


class WarehouseNotFoundError(NamespaceNotFoundError):
    """A warehouse the registry does not hold, or one its caller may not see: code 1, since a warehouse is the first
    namespace level of every name in it."""


class RoleNotFoundError(NamespaceNotFoundError):
    """A role its project does not hold, or one its caller may not see: code 1, the code of the container a role is
    answered as elsewhere (2 for a name its project holds, 3 while a declared role holds it)."""


class LabelNotFoundError(NamespaceNotFoundError):
    """A label its project does not define: code 1, the code of the vocabulary it belongs to, whose delete is refused as a
    container's while an object carries it (``NamespaceNotEmpty``, code 3)."""


class PrincipalRecordNotFoundError(NamespaceNotFoundError):
    """A principal the offboarding door never removed, so it holds no deletion record: code 1, as every object the
    catalog keeps beside the spec's tables answers, never code 4, which says a table is missing."""
