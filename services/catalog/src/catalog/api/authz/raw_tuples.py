"""What the estate admin's tuple editor refuses to write, beside what the model does.

The editor writes past the other doors' rules, and a tuple it wrote wrongly would hand its rights to people the estate admin
never named: a project's managers decide who is in the project's roles, and whoever later makes an object of a warehouse's or
project's id finds the grants left on it. Roles nested too deep would leave every check of the people in them unanswered.
"""

from lance_namespace import InvalidInputError, NamespaceNotFoundError, TableNotFoundError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple

from catalog.api.authz import grant_authority
from catalog.api.authz.objects import trashed_among
from catalog.api.dependencies import Resolver
from catalog.core.identifiers import is_spelled_as_a_uuid
from catalog.core.not_found import ProjectNotFoundError, WarehouseNotFoundError
from catalog.services import project_admins, projects
from lakehouse.governed import fga_reads
from lakehouse.records import table_rows


__all__ = ["refuse_a_write"]


#: The relation that says which project a role or a warehouse belongs to.
_PROJECT = "project"
#: The relation through which a project names its warehouses.
_CHILD = "child"
#: What belongs to no project.
_NO_PROJECT: frozenset[str | None] = frozenset({None})
#: Where a label's curator lets a project's role use the label.
_LABEL_DOOR = "; its curator grants a project's role `apply` or `pass_grants` at POST /management/v1/classification/{id}/access/grant"


async def refuse_a_write(client: OpenFgaClient, resolver: Resolver, tup: ClientTuple, *, named: list[str] | None) -> None:
    """Refuse a tuple on an object that does not exist, one that puts a role outside its project, and one that nests a role too deep.

    `named` is the name the caller gave a table or namespace by, which was found to stand. It is `None` for any other object
    and for one given by its uuid.

    Raises:
        InvalidInputError: The subject is a project's role and the object is not that project's, the tuple ties a role or a
            warehouse to a project it is not in, the object is an estate other than the one there is, or the tuple nests a role past
            `project_admins.MAX_ROLE_CHAIN` or in a ring.
        ProjectNotFoundError: No such project.
        WarehouseNotFoundError: No such warehouse.
        RoleNotFoundError: No role has the uuid.
        TableNotFoundError: No table has the uuid.
        NamespaceNotFoundError: No namespace is known by the uuid.
        ServiceUnavailableError: OpenFGA or the catalog's database did not answer.
    """
    held_by = frozenset({await resolver.project_of(named[0])}) if named is not None else await _projects_of(client, resolver, tup.object)
    if tup.relation == _PROJECT:
        await _refuse_another_project(resolver, tup.object, project=tup.user)
    elif tup.relation == _CHILD and tup.object.startswith("project:"):
        await _refuse_another_project(resolver, tup.user, project=tup.object)
    if tup.user.startswith("role:"):
        instead = _LABEL_DOOR if tup.object.startswith("classification:") else ""
        await grant_authority.refuse_a_role_of_another_project(client, resolver, tup.user, named=tup.object, held_by=held_by, instead=instead)
    await project_admins.refuse_a_chain_past_the_bound(client, tup)


async def _projects_of(client: OpenFgaClient, resolver: Resolver, obj: str) -> frozenset[str | None]:
    """The projects `obj` belongs to, `None` for what belongs to none; refused where the catalog holds no such object.

    A classification label belongs to no project and has no record, so any is taken.
    """
    kind, _, object_id = obj.partition(":")
    match kind:
        case "estate":
            if obj != (root := resolver.settings.fga_root_object):
                raise InvalidInputError(f"there is one estate, {root}: {obj!r} names no other")
            return _NO_PROJECT
        case "project":
            async with (await resolver.database()).reading() as session:
                if not await projects.stands(session, object_id):
                    raise ProjectNotFoundError(f"project not found: {object_id}")
            return frozenset({object_id})
        case "warehouse":
            if await resolver.warehouse_root(object_id) is None:
                raise WarehouseNotFoundError(f"warehouse not found: {object_id}")
            return frozenset({await resolver.project_of(object_id)})
        case "role":
            return await grant_authority.projects_of_role(client, resolver, object_id) or _NO_PROJECT
        case "table":
            async with (await resolver.database()).reading() as session:
                row = (await table_rows.of_uuids(session, [object_id])).get(object_id)
            if row is None:
                raise TableNotFoundError(f"table not found: {object_id}")
            return frozenset({await resolver.project_of(row.segments[0])})
        case "namespace":
            return await _projects_of_namespace(client, resolver, obj)
        case _:
            return _NO_PROJECT


async def _projects_of_namespace(client: OpenFgaClient, resolver: Resolver, obj: str) -> frozenset[str | None]:
    """The projects of a namespace given by its uuid, read from its edges.

    A namespace has no row that says it stands, and an index knows it by name. Its `parent` edge is written before it is
    made, but its container names it by a `child` edge only once it stands, and that edge goes first when it is removed.

    Raises:
        NamespaceNotFoundError: No container names it and the trash does not hold it.
    """
    above = await _parents(client, obj)
    if not await _named_by_one(client, above, obj) and not await trashed_among(await resolver.database(), [obj]):
        raise NamespaceNotFoundError(f"no container names {obj} and the trash does not hold it: if it stands, name it by its name")
    found: set[str | None] = set()
    seen = {obj}
    while above:
        found |= {await resolver.project_of(container.removeprefix("warehouse:")) for container in above if container.startswith("warehouse:")}
        further = {container for container in above if container.startswith("namespace:")} - seen
        seen |= further
        above = {parent for container in further for parent in await _parents(client, container)}
    return frozenset(found) or _NO_PROJECT


async def _parents(client: OpenFgaClient, obj: str) -> set[str]:
    """The containers `obj` inherits from."""
    return {tup.user for tup in await fga_reads.read_object_tuples(client, obj) if tup.relation == "parent"}


async def _named_by_one(client: OpenFgaClient, containers: set[str], obj: str) -> bool:
    """Whether one of `containers` holds the `child` edge that names `obj`."""
    for container in containers:
        found, _ = await fga_reads.read_tuples(client, user=obj, relation="child", obj=container, page_size=1)
        if found:
            return True
    return False


async def _refuse_another_project(resolver: Resolver, obj: str, *, project: str) -> None:
    """Refuse an edge between the role or warehouse `obj` and another project than its row names.

    Whoever manages the project an edge names manages the role, or administers the warehouse, and a project's own edge
    shows it to whoever sees something in the warehouse. A role known by name has no row, and the estate's own warehouse
    has no project, so neither is given one.
    """
    kind, _, object_id = obj.partition(":")
    if kind == "role":
        recorded = await resolver.role_project(object_id) if is_spelled_as_a_uuid(object_id) else None
    else:
        recorded = await resolver.project_of(object_id)
    if recorded is None or project != f"project:{recorded}":
        belongs = f"project {recorded!r}" if recorded is not None else "no project"
        raise InvalidInputError(f"{obj} belongs to {belongs} and cannot be given to {project}")
