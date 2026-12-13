"""The door a request came through, named on every audit record it makes (``audit.route``).

A verdict names the relation it decided, and one relation is asked by several doors (``can_drop`` by a table's drop, its
undrop, its retention policy and its garbage collection), so the relation alone does not tell a drop from a retention
change. The door is the request's method and the template of the route it matched, which is the catalog's own text:
never the path it was sent, which carries the caller's names.
"""

from fastapi import Request
from fastapi.routing import APIRoute

from lakehouse.governed.audit import serving_route


__all__ = ["name_the_door"]


async def name_the_door(request: Request) -> None:
    """Name the request's door on every record the rest of it makes (`lakehouse.governed.audit.serving_route`).

    The router's first dependency, so every record its rungs make names the door too, its verdicts among them; its
    authentication is judged before it is routed, before its body is read, and names none. A coroutine, so it runs in the
    request's own task, whose context the door's handler and every thread it hands work to copy.
    """
    route = request.scope.get("route")
    if isinstance(route, APIRoute):
        serving_route(f"{request.method} {route.path_format}")
