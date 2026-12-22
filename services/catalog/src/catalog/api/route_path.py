"""The path every gate that decides by path must read.

A server run with a root path leaves the prefix on `scope["path"]`, and routing matches with it off. A gate reading the
raw path would recognise no route, and the authorization guard would let an unauthorized caller through.
`request.url.path` is unsafe too: it ends at a `?` or `#` inside a name.
"""

from starlette._utils import get_route_path
from starlette.types import Scope


def route_path(scope: Scope) -> str:
    """The path as routing matches it: `scope["path"]` with the server's `root_path` taken off."""
    return get_route_path(scope)
