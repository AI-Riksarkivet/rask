"""Checks on the project, warehouse, namespace and table hierarchy that ask OpenFGA nothing."""

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    InvalidInputError,
    LanceNamespace,
    NamespaceExistsRequest,
    NamespaceNotEmptyError,
    NamespaceNotFoundError,
    UnsupportedOperationError,
)

from catalog.api.authz.objects import GovernedObject
from catalog.core import native
from catalog.core.identifiers import MAX_NAMESPACE_DEPTH
from catalog.core.not_found import ProjectNotFoundError
from catalog.services import object_uuids, protections
from catalog.services import projects as project_registry
from catalog.services.protections import ProtectedContainerError, ProtectedTableError, require_not_protected
from catalog.services.table_claims import ResolvedTable
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.problems.ns_errors import ProblemExtensions
from lakehouse.records import warehouse_records
from lakehouse.records.project_records import ProjectRecord
from lakehouse.records.warehouse_records import WarehouseRecord


__all__ = [
    "BytesAwaitingPurgeError",
    "ContainerHoldsError",
    "HeldInTrashError",
    "ProtectedContainerError",
    "ProtectedTableError",
    "hold_a_namespace_row",
    "protected_descendants",
    "require_descendants_unprotected",
    "require_namespace_as_identified",
    "require_namespace_depth",
    "require_not_protected",
    "require_parent_exists",
    "require_project_exists",
    "require_table_unprotected",
    "standing_project",
    "standing_warehouse",
]


async def require_parent_exists(ns: LanceNamespace, segments: list[str]) -> None:
    """Refuse a table named in a namespace that does not exist; call it before anything is written.

    No cascade and no grant on a parent would reach such a table. A backend without the optional `namespace_exists`
    operation passes.

    Raises:
        NamespaceNotFoundError: The namespace does not exist.
    """
    parent = segments[:-1]
    try:
        await run_in_threadpool(native.call, ns, "namespace_exists", NamespaceExistsRequest(id=parent))
    except UnsupportedOperationError:
        return
    except NamespaceNotFoundError as exc:
        ident = fga_ids.canonical_object_id(segments)
        parent_id = fga_ids.canonical_object_id(parent)
        raise NamespaceNotFoundError(
            f"cannot create '{ident}': its parent namespace '{parent_id}' does not exist. "
            f"Create it first (POST /v1/namespace/{parent_id}/create, or POST /management/v1/warehouses "
            "for a warehouse) — a table whose namespace is absent is invisible to every "
            "cascade and to every parent-scoped grant."
        ) from exc


def require_namespace_depth(segments: list[str]) -> None:
    """Refuse a namespace of `MAX_NAMESPACE_DEPTH` segments or more; call it before anything is written.

    `can_get_metadata` is recursive through `child`, and OpenFGA answers a check on too deep a tree with an error. One such
    namespace would make metadata reads answer 503 for users of the whole warehouse.

    Raises:
        InvalidInputError: The namespace is nested too deep.
    """
    if len(segments) >= MAX_NAMESPACE_DEPTH:
        raise InvalidInputError(
            f"namespace {fga_ids.canonical_object_id(segments)!r} nests {len(segments)} levels deep; the maximum is "
            f"{MAX_NAMESPACE_DEPTH - 1}. Deeper trees exceed what the authorization model can resolve, "
            f"which takes metadata reads down for the whole warehouse rather than denying just this one."
        )


class ContainerHoldsError(ProblemExtensions, NamespaceNotEmptyError):
    """A container that cannot be deleted while it holds children, whose ids the problem body lists as `holds`.

    Raise it only after the caller is authorized to delete the container, because the ids disclose what is in it.
    """

    def __init__(self, message: str, *, holds: list[str]) -> None:
        super().__init__(message)
        self.extensions = {"holds": holds}


class HeldInTrashError(ContainerHoldsError):
    """A warehouse or namespace with objects in the trash that an undrop would restore into it."""


class BytesAwaitingPurgeError(ContainerHoldsError):
    """A warehouse whose bucket still holds the bytes of destroyed tables, which maintenance has yet to delete.

    A cascade does not remove them. The caller waits, with the warehouse active, or purges the bucket.
    """


async def require_namespace_as_identified(ns: LanceNamespace, namespace: GovernedObject) -> None:
    """Refuse to act on `namespace` by name once that name holds another namespace, or none.

    The backend addresses a namespace by name alone. If it was dropped and created again after the request was authorized,
    the request would act on a namespace its caller was never authorized on.

    Raises:
        ConcurrentModificationError: The name holds another namespace, or none.
    """
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, namespace.segments)
    object_uuids.require_standing_as_identified(namespace.segments, identified=namespace.uuid, standing=standing)


async def hold_a_namespace_row(ns: LanceNamespace, namespace: GovernedObject, *, database: Database) -> None:
    """Give `namespace` a row in the catalog's database, then check that its name still holds it.

    A namespace has no row until a change needs one. The row is written before the check so that a drop the check does not
    see deletes it, and the caller's change, which must find the row, does not land.

    Raises:
        ConcurrentModificationError: The name holds another namespace, or none; a row written here is removed.
    """
    async with database.filing() as session:
        wrote = await protections.write_namespace_row(session, namespace.uuid)
    try:
        await require_namespace_as_identified(ns, namespace)
    except ConcurrentModificationError:
        if wrote:
            async with database.filing() as session:
                await protections.forget_bare_namespace_row(session, namespace.uuid)
        raise


async def require_table_unprotected(database: Database, table: ResolvedTable, *, force: bool) -> None:
    """Refuse to destroy any of `table` while it is protected, unless `force`.

    Raises:
        TableNotFoundError: The name resolved to no table.
        ProtectedTableError: The table is protected.
    """
    if force:
        return
    armer = await protections.armer(database, table.require_uuid())
    require_not_protected(protected=armer is not None, kind="table", obj_id=fga_ids.canonical_object_id(table.segments), force=False)


async def require_project_exists(database: Database, project: str) -> None:
    """Refuse an operation on a project that does not exist, or whose delete has started.

    Raises:
        ProjectNotFoundError: The project is absent or being deleted.
    """
    if await standing_project(database, project) is None:
        raise project_not_found(project)


async def standing_project(database: Database, project: str) -> ProjectRecord | None:
    """The project's record, read in a transaction of its own; `None` when there is none or its delete has started."""
    async with database.reading() as session:
        return await project_registry.get_project(session, project)


async def standing_warehouse(database: Database, warehouse_id: str) -> WarehouseRecord | None:
    """The warehouse's record, read in a transaction of its own; `None` when there is none."""
    async with database.reading() as session:
        return await warehouse_records.get_warehouse(session, warehouse_id)


def project_not_found(project: str) -> ProjectNotFoundError:
    """The refusal of a warehouse whose project does not exist, saying how to create it."""
    return ProjectNotFoundError(
        f"project not found: {project}. A warehouse must belong to an existing project "
        f"(project > warehouse > namespace > table) — create it first: POST /management/v1/projects "
        f'with {{"id": "{project}"}}.'
    )


async def require_descendants_unprotected(database: Database, descendants: list[GovernedObject], *, force: bool) -> None:
    """Refuse a cascade that would destroy a protected descendant, unless `force`; the refusal names the first one.

    Raises:
        ProtectedTableError: A table among them is protected.
        ProtectedContainerError: A namespace among them is protected.
    """
    if force:
        return
    for item in await protected_descendants(database, descendants):
        require_not_protected(protected=True, kind=item.kind, obj_id=fga_ids.canonical_object_id(item.segments), force=False)


async def protected_descendants(database: Database, descendants: list[GovernedObject]) -> list[GovernedObject]:
    """The protected objects among `descendants`, in the order given."""
    if not descendants:
        return []
    async with database.reading() as session:
        armed = await protections.armed_among(session, [item.uuid for item in descendants])
    return [item for item in descendants if item.uuid in armed]
