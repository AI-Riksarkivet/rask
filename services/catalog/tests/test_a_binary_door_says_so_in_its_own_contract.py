"""A door that answers bytes says so in the OpenAPI that clients are generated from.

FastAPI takes the 200 content type from `responses=` on the decorator and never sees the `media_type` a `Response` is built
with, so without `responses=` an Arrow door is published as JSON.
"""

import logging

import pytest
from fastapi import FastAPI

from catalog.api.v1.endpoints import data as door
from lakehouse.problems.ns_errors import install_problem_handlers


_JSON = "application/json"


def _declared_media(route_path: str, method: str) -> set[str]:
    """What the generated OpenAPI says this door answers with on 200."""
    app = FastAPI()
    install_problem_handlers(app, logging.getLogger(__name__))
    app.include_router(door.spec_router)
    app.include_router(door.management_router)
    operation = app.openapi()["paths"][route_path][method]
    return set(operation.get("responses", {}).get("200", {}).get("content", {}))


@pytest.mark.parametrize(
    ("path", "method", "expected"),
    [
        ("/v1/table/{id}/query", "post", door.ARROW_FILE),
        ("/management/v1/table/{id}/changes", "post", door.ARROW_FILE),
    ],
)
def test_an_arrow_door_declares_arrow_and_not_json(path: str, method: str, expected: str) -> None:
    declared = _declared_media(path, method)

    assert expected in declared, f"{method.upper()} {path} answers {expected} but its contract declares {declared or 'nothing'}"
    assert _JSON not in declared, f"{method.upper()} {path} still advertises {_JSON}"
