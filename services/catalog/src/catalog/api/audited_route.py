"""The route a request came through, named on every audit record it makes (`audit.route`).

Several routes ask one relation, so the relation alone does not say what was attempted. The record carries the route's
template, since the path as sent holds the caller's names.
"""

from fastapi import Request
from fastapi.routing import APIRoute

from lakehouse.governed.audit import serving_route


__all__ = ["name_the_door"]


async def name_the_door(request: Request) -> None:
    """Name the request's route on every audit record made after this.

    Must stay the router's first dependency, or an authorization verdict names no route. Must stay a coroutine: the
    name is a context variable, and only the request's own task passes its context on to the handler. Authentication
    runs before routing, so its record names none.
    """
    route = request.scope.get("route")
    if isinstance(route, APIRoute):
        serving_route(f"{request.method} {route.path_format}")
