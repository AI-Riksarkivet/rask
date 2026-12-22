"""A body the authorization gate reads to decide and cannot parse is the caller's malformed request: 400, never a 500.

The grant doors' gate reads the rung from the body, and the batch doors' gate the tables, before the route's own model does.
FastAPI parses a body first only when it is declared JSON, so a body of another type meets the gate's read first.
"""

from typing import Any

import pytest


GRANT = "/management/v1/namespace/lance_catalog$bronze/access/grant"
BATCH = "/v1/table/batch-commit"

#: Lists nested deeper than the interpreter's parser follows (about 65,000 on Python 3.15.2), which raises `RecursionError`,
#: no `ValueError`. A parser that followed these would leave a list, which either door refuses 400 too.
NESTED = b"[" * 200_000 + b"]" * 200_000


@pytest.mark.parametrize(
    ("door", "body"),
    [
        pytest.param(GRANT, b"{", id="a-grant"),
        pytest.param(BATCH, b"{", id="a-batch"),
        pytest.param(GRANT, NESTED, id="a-grant-nested-too-deep"),
        pytest.param(BATCH, NESTED, id="a-batch-nested-too-deep"),
    ],
)
def test_a_body_the_gate_cannot_parse_is_refused_400(governed_catalog: Any, door: str, body: bytes) -> None:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    alice = governed_catalog.bearer("alice")
    assert governed_catalog.create_in_the_estate("alice", "bronze").status_code == 200

    refused = governed_catalog.client.post(door, content=body, headers={**alice, "Content-Type": "text/plain"})

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (400, "application/problem+json", 13), refused.text
