"""The catalog reads a request's path as its client spelled it: a name spelled as pylance's Rust client spells it (a space
as a bare `+`, a `+` as `%2B`) reaches routing as the name, and the same path under the public prefix reaches it
unchanged ([[LH-526]]).

Driven at the layer's ASGI entry, as the server hands it a request: ``raw_path`` as sent, ``path`` decoded as uvicorn
decodes it.
"""

import asyncio
from urllib.parse import quote_plus, unquote

from hypothesis import given
from hypothesis import strategies as st
from starlette.applications import Starlette
from starlette.types import Message, Receive, Scope, Send

from catalog.api.path_reading import PathReadingMiddleware
from tests.catalog_settings import catalog_settings


PREFIX = "/api/catalog"

#: Names a client may send: any text holding no `$` (the delimiter), `/` or control character, drawn half from the
#: characters the client and the server spell differently (a space, `+`, `%`).
names = st.text(
    st.one_of(st.sampled_from(" +%a"), st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"], exclude_characters="$/")), min_size=1, max_size=20
)


def _routed_path(raw: str, prefix: str) -> str:
    """The path the layer beneath the reader routes on, for a request whose client sent ``raw``."""
    app = Starlette()
    app.state.settings = catalog_settings(public_path_prefix=prefix)
    seen: list[str] = []

    async def beneath(scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(scope["path"])

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(_message: Message) -> None:
        return None

    scope: Scope = {"type": "http", "raw_path": raw.encode("ascii"), "path": unquote(raw), "app": app}
    asyncio.run(PathReadingMiddleware(beneath)(scope, receive, send))
    return seen[0]


def _spelled(segments: list[str]) -> str:
    return "/v1/table/" + "$".join(quote_plus(name, safe="") for name in segments) + "/describe"


@given(st.lists(names, min_size=1, max_size=4))
def test_a_name_spelled_as_the_client_spells_it_reaches_routing_as_the_name(segments: list[str]) -> None:
    assert _routed_path(_spelled(segments), "") == "/v1/table/" + "$".join(segments) + "/describe"


@given(st.lists(names, min_size=1, max_size=4))
def test_a_path_under_the_public_prefix_reaches_routing_as_it_does_without_it(segments: list[str]) -> None:
    spelled = _spelled(segments)

    assert _routed_path(PREFIX + spelled, PREFIX) == _routed_path(spelled, PREFIX)
