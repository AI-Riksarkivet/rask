"""The catalog's OpenAPI document lists, on a spec operation, the query parameters of the spec and no others.

A few operations also take parameters of the catalog's own. Those work, and the document leaves them out.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from tests.app_state import app_of


_SPEC = Path(__file__).resolve().parents[2] / "lance_docs" / "ns_catalog" / "spec.yaml"
_METHODS = frozenset({"get", "put", "post", "delete", "patch"})
#: The headers that name the run a write belongs to.
_RUN_HEADERS = frozenset({("header", name) for name in ("x-rask-run-id", "x-rask-job-namespace", "x-rask-job", "x-rask-inputs")})
#: Headers of the catalog's own that the document does list (ADR 0067).
_KEPT_HEADERS = frozenset({("header", "x-lance-originator"), ("header", "Idempotency-Key")}) | _RUN_HEADERS


def _parameters(document: dict[str, Any]) -> dict[tuple[str, str], frozenset[tuple[str, str]]]:
    """The place and name of each operation's parameters by its method and path, without the path parameters."""
    shared = document.get("components", {}).get("parameters", {})

    def named(parameter: dict[str, Any]) -> tuple[str, str]:
        resolved = shared[parameter["$ref"].rsplit("/", 1)[-1]] if "$ref" in parameter else parameter
        return resolved["in"], resolved["name"]

    return {
        (method.upper(), re.sub(r"\{[^}]+\}", "{}", path)): frozenset(
            place for place in map(named, [*item.get("parameters", []), *operation.get("parameters", [])]) if place[0] != "path"
        )
        for path, item in document["paths"].items()
        for method, operation in item.items()
        if method in _METHODS
    }


def test_each_spec_operation_advertises_the_parameters_the_spec_gives_it(client: TestClient) -> None:
    listed = _parameters(yaml.safe_load(_SPEC.read_text()))
    served = _parameters(app_of(client).openapi())

    assert {operation: served.get(operation, frozenset()) - _KEPT_HEADERS for operation in listed} == listed


def test_the_doors_that_record_a_run_declare_the_headers_that_name_it(client: TestClient) -> None:
    """A client generated from the document can name a run only through parameters the document declares."""
    served = _parameters(app_of(client).openapi())

    declaring = {operation: parameters & _RUN_HEADERS for operation, parameters in served.items() if parameters & _RUN_HEADERS}

    assert declaring == {("POST", f"/v1/table/{{}}/{door}"): _RUN_HEADERS for door in ("create", "insert", "merge_insert")}


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("/v1/table/lance_catalog$nsx$tx/drop", "purge=notabool"),
        ("/v1/namespace/lance_catalog$nsx/drop", "force=notabool"),
    ],
)
def test_a_hidden_parameter_is_still_bound_on_the_wire(client: TestClient, path: str, query: str) -> None:
    """FastAPI ignores a parameter no handler takes, so a refused bad value shows that this one is still read.

    The problem's type is checked because a 400 alone could have another cause.
    """
    response = client.post(f"{path}?{query}")

    assert response.json().get("type", "").endswith("/validation"), (
        f"{path}?{query} was not refused as a validation error (got {response.status_code} "
        f"{response.json()}) — the parameter is no longer bound, so hiding it from the document has "
        "become removing it from the wire"
    )
