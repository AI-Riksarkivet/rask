"""What the router reads off a request before it decides."""

from collections.abc import Iterator, Mapping
from typing import Annotated, Final

from fastapi import Query, Request, params
from fastapi.dependencies.utils import get_flat_params
from fastapi.routing import APIRoute
from lance_namespace import InvalidInputError

from catalog.api.authz.rungs import BATCH_PATHS, CREATE_ON_PARENT_SUFFIXES, MOST_TABLES_IN_A_BATCH, WAREHOUSE_NAME_SUFFIXES, resource_for, route_suffix
from catalog.api.route_path import route_path
from catalog.core.identifiers import parse_identifier, rename_destination, require_new_name
from catalog.core.modes import DropMode
from catalog.core.storable import why_not_storable
from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER


__all__ = [
    "DelimiterQuery",
    "batch_ids",
    "declines_credentials",
    "json_body_or_400",
    "json_body_or_none",
    "rename_landing",
    "require_rename_within_its_warehouse",
    "require_request_names",
    "skips_what_is_absent",
]


def _string_list(value: object) -> list[str] | None:
    """`value` when it is a list of strings, else `None`."""
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) and all(isinstance(item, str) for item in value) else None


async def json_body_or_none(request: Request) -> object:
    """The request's JSON body, or `None` when it cannot be read; the endpoint's own validation refuses such a body.

    The parser raises `RecursionError` on values nested too deeply.
    """
    try:
        return await request.json()
    except ValueError, RecursionError:
        return None


async def json_body_or_400(request: Request) -> object:
    """The request's JSON body, for a check that cannot decide without it.

    Raises:
        InvalidInputError: The body is not JSON, or nests values deeper than the parser follows.
    """
    try:
        return await request.json()
    except ValueError as exc:
        raise InvalidInputError("the request body is not JSON") from exc
    except RecursionError as exc:
        raise InvalidInputError("the request body nests its values too deeply to be read") from exc


async def skips_what_is_absent(request: Request) -> bool:
    """Whether a namespace drop's body asks for success when the namespace does not exist; the endpoint refuses an unknown mode."""
    body = await json_body_or_none(request)
    mode = body.get("mode") if isinstance(body, dict) else None
    try:
        return isinstance(mode, str) and DropMode.parse(mode) is DropMode.SKIP
    except InvalidInputError:
        return False


async def declines_credentials(request: Request) -> bool:
    """Whether a table describe's body asks for no storage credentials; one it does not speak of is offered them."""
    body = await json_body_or_none(request)
    return isinstance(body, dict) and body.get("vend_credentials") is False


def batch_ids(body: Mapping[str, object]) -> Iterator[tuple[str | None, list[str]]]:
    """Each table id a batch's body names, with its operation.

    The operation is `None` for an item of `entries`, else its key in `operations` (`declare_table`, `deregister_table`,
    ...). A malformed item is skipped; the endpoint's own model refuses it.
    """
    entries = body.get("entries")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and (segments := _string_list(entry.get("id"))) is not None:
            yield None, segments
    operations = body.get("operations")
    for operation in operations if isinstance(operations, list) else []:
        if not isinstance(operation, dict):
            continue
        for kind, sub in operation.items():
            if isinstance(sub, dict) and (segments := _string_list(sub.get("id"))) is not None:
                yield str(kind), segments


def _renamed_to(body: object, source: list[str]) -> list[str] | None:
    """The identifier a rename's body moves `source` to, or `None` when the body gives no table name."""
    if not isinstance(body, dict):
        return None
    name = body.get("new_table_name")
    if not isinstance(name, str):
        return None
    return rename_destination(source, _string_list(body.get("new_namespace_id")), name)


async def rename_landing(request: Request, segments: list[str]) -> tuple[str, ...]:
    """The identifier a rename moves the table to, or `segments` when the body names none, which the endpoint refuses with 400."""
    destination = _renamed_to(await json_body_or_none(request), segments)
    return tuple(segments if destination is None else destination)


#: The spec's `delimiter` query parameter, which `require_request_names` declares on every route.
DelimiterQuery = Annotated[str | None, Query(description="The separator used in the identifier. Must be `$`, the default; any other is refused with 400.")]


async def require_request_names(request: Request, delimiter: DelimiterQuery = None) -> None:
    """Refuse a malformed request with 400, on every route, after authentication and before authorization.

    A malformed request answered 403 would send its caller to ask for a grant that cannot help. An identifier is held to
    the naming rule only where the request gives an object its name: a create, a rename's destination, a batch's ids.

    Raises:
        InvalidInputError: The request holds text, an integer or an id no store takes; `delimiter` is not `$`; the route
            does not declare a query parameter; an identifier is empty or holds a segment that is not a name; the path id
            is a warehouse's or lies outside a warehouse's namespace on a route that cannot take it; a rename names another
            warehouse; or a batch names more than `MOST_TABLES_IN_A_BATCH` tables.
    """
    await _require_what_the_stores_hold(request)
    _require_an_id_openfga_takes(request)
    if delimiter is not None and delimiter != CATALOG_DELIMITER:
        raise InvalidInputError(
            f"this catalog splits identifiers with {CATALOG_DELIMITER!r}, not {delimiter!r}. "
            f"Send the identifier separated by {CATALOG_DELIMITER!r}, or omit `delimiter`."
        )
    _require_query_parameters_the_door_defines(request)
    for segments in await _identifiers_given(request):
        if not segments:
            raise InvalidInputError("an object is given a name: an empty identifier names the root namespace, which no door makes")
        require_new_name(segments)
    _require_a_name_inside_a_warehouse(request)
    await _require_a_rename_within_its_warehouse(request)


async def _require_what_the_stores_hold(request: Request) -> None:
    """Refuse a request whose path, query or JSON body holds text or an integer no store can keep.

    A body is read only where the route declares one, so an Arrow stream is left unread. An integer in the query is still
    text here, so its parameter must declare the bound itself (`MAX_INTEGER`).
    """
    route = request.scope.get("route")
    body = await json_body_or_none(request) if isinstance(route, APIRoute) and route.body_field is not None else None
    query = [text for pair in request.query_params.multi_items() for text in pair]
    for part, held in (("path", list(request.path_params.values())), ("query", query), ("body", body)):
        if (why := why_not_storable(held)) is not None:
            raise InvalidInputError(f"the request's {part} cannot be stored: {why}")


#: Management path segments followed by an id OpenFGA is asked about as written, with the object type of each.
_ASKED_AS_WRITTEN: Final = frozendict(
    {"project": "project", "projects": "project", "warehouse": "warehouse", "warehouses": "warehouse", "classification": "classification"}
)


def _require_an_id_openfga_takes(request: Request) -> None:
    """Refuse the id of a project, warehouse or label that OpenFGA cannot hold.

    OpenFGA answers a check on such an id with an error, which would otherwise be reported as an outage.
    """
    mount, _, rest = route_path(request.scope).removeprefix("/management/v1/").partition("/")
    kind = _ASKED_AS_WRITTEN.get(mount)
    identifier = rest.partition("/")[0]
    if kind is not None and identifier and not fga_ids.is_object_id(f"{kind}:{identifier}"):
        raise InvalidInputError(f"{identifier!r} is no {kind}'s id")


def _require_query_parameters_the_door_defines(request: Request) -> None:
    """Refuse a query parameter the route does not declare (ADR 0232).

    FastAPI ignores one, so a version sent in the query of a route that takes it in the body would be answered 200 for the
    latest version.
    """
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        return
    defined = {field.alias for field in get_flat_params(route.dependant) if isinstance(field.field_info, params.Query)} | {"delimiter"}
    if undefined := sorted(set(request.query_params) - defined):
        raise InvalidInputError(
            f"this door defines no query parameter {', '.join(map(repr, undefined))}: it takes {', '.join(sorted(defined))}, and anything else rides the body"
        )


def _require_a_name_inside_a_warehouse(request: Request) -> None:
    """Refuse a path id that is a warehouse's on a route that changes namespaces, or a table's with no namespace above it.

    A name's first segment is its warehouse, so a namespace id of one segment names the warehouse itself, and a table or
    view has at least three segments.
    """
    path = route_path(request.scope)
    object_id = request.path_params.get("id")
    resource = resource_for(path)
    if object_id is None or resource not in ("namespace", "table", "materialized_view"):
        return
    segments = parse_identifier(object_id)
    if not segments:
        return
    if resource != "namespace":
        if len(segments) < 3:
            raise InvalidInputError(
                f"{resource.replace('_', ' ')} '{fga_ids.canonical_object_id(segments)}' is not inside a namespace of a warehouse: "
                f"name it <warehouse>{CATALOG_DELIMITER}<namespace>{CATALOG_DELIMITER}<name>"
            )
        return
    if len(segments) == 1 and route_suffix(path, resource, object_id) not in WAREHOUSE_NAME_SUFFIXES:
        raise InvalidInputError(
            f"'{segments[0]}' names a warehouse, which is created, changed and deleted at /management/v1/warehouses. "
            f"A namespace is named <warehouse>{CATALOG_DELIMITER}<namespace>."
        )


def require_rename_within_its_warehouse(source: list[str], destination: list[str]) -> None:
    """Refuse a rename whose destination is not a table name in the source's own warehouse.

    A rename changes a name and moves no bytes, and a table's bytes lie in its warehouse's bucket.

    Raises:
        InvalidInputError: `destination` is in another warehouse, or in no namespace.
    """
    if len(destination) < 3 or destination[0] != source[0]:
        raise InvalidInputError(
            f"table '{fga_ids.canonical_object_id(source)}' cannot be renamed to '{fga_ids.canonical_object_id(destination)}': a rename keeps a "
            f"table in its warehouse, so the new name is {source[0]}{CATALOG_DELIMITER}<namespace>{CATALOG_DELIMITER}<table>"
        )


async def _require_a_rename_within_its_warehouse(request: Request) -> None:
    """Refuse a rename into another warehouse, whatever its caller holds in either."""
    path, object_id = route_path(request.scope), request.path_params.get("id")
    if object_id is None or resource_for(path) != "table" or route_suffix(path, "table", object_id) != "rename":
        return
    source = parse_identifier(object_id)
    if (destination := _renamed_to(await json_body_or_none(request), source)) is not None:
        require_rename_within_its_warehouse(source, destination)


async def _identifiers_given(request: Request) -> list[list[str]]:
    """The identifiers `request` gives to objects: a create's path id, a rename's destination, a batch's ids."""
    path = route_path(request.scope)
    if path.rstrip("/") in BATCH_PATHS:
        body = await json_body_or_none(request)
        named = [segments for _kind, segments in batch_ids(body)] if isinstance(body, dict) else []
        if len(named) > MOST_TABLES_IN_A_BATCH:
            raise InvalidInputError(f"a batch names at most {MOST_TABLES_IN_A_BATCH} tables, and this one names {len(named)}")
        return named
    object_id = request.path_params.get("id")
    resource = resource_for(path)
    if object_id is None or resource is None:
        return []
    suffix = route_suffix(path, resource, object_id)
    if suffix in CREATE_ON_PARENT_SUFFIXES.get(resource, frozenset()):
        return [parse_identifier(object_id)]
    if resource == "table" and suffix == "rename":
        destination = _renamed_to(await json_body_or_none(request), parse_identifier(object_id))
        return [] if destination is None else [destination]
    return []
