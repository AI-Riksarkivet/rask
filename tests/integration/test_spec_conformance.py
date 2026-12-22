"""The catalog serves the Lance Namespace spec's operations under `/v1`, and nothing of its own there.

Its own doors are under `/management/v1`. The routes are read from the OpenAPI document, because starlette does not list
the routes of an included router on `app.routes`.
"""

import logging
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from lakehouse.problems.spec_routes import SPEC_ROUTES
from lakehouse.schemas.health import Readiness, ReadinessStatus
from lakehouse.service_app.factory import build_service_app
from tests.app_state import app_of


_SPEC = Path(__file__).resolve().parents[2] / "lance_docs" / "ns_catalog" / "spec.yaml"
_METHODS = frozenset({"get", "put", "post", "delete", "patch"})


def _ops(paths: dict[str, Any]) -> set[tuple[str, str]]:
    """The method and path of each operation, with every path parameter written `{}` whatever its name."""
    out: set[tuple[str, str]] = set()
    for path, item in paths.items():
        structural = re.sub(r"\{[^}]+\}", "{}", path)
        out.update((m.upper(), structural) for m in item if m.lower() in _METHODS)
    return out


def _spec() -> dict[str, Any]:
    return yaml.safe_load(_SPEC.read_text())


def _error_statuses(paths: dict[str, Any]) -> dict[tuple[str, str], frozenset[str]]:
    """The 4xx and 5xx statuses each operation declares, by its method and path."""
    return {
        (method.upper(), re.sub(r"\{[^}]+\}", "{}", path)): frozenset(str(status) for status in operation.get("responses", {}) if str(status)[0] in "45")
        for path, item in paths.items()
        for method, operation in item.items()
        if method.lower() in _METHODS
    }


def test_every_spec_operation_publishes_the_error_statuses_the_spec_lists(client: TestClient) -> None:
    """Each operation also lists 406, the spec's status for an unsupported request, which any of them may answer."""
    listed = _error_statuses(_spec().get("paths", {}))
    served = _error_statuses(app_of(client).openapi().get("paths", {}))

    assert {operation: served.get(operation) for operation in listed} == {operation: statuses | {"406"} for operation, statuses in listed.items()}


def _operation_ids(paths: dict[str, Any]) -> dict[tuple[str, str], str]:
    """Each operation's name, by its method and path."""
    return {
        (method.upper(), re.sub(r"\{[^}]+\}", "{}", path)): operation["operationId"]
        for path, item in paths.items()
        for method, operation in item.items()
        if method.lower() in _METHODS
    }


def test_every_operation_has_a_set_name_and_two_of_one_name_build_no_app(client: TestClient) -> None:
    """A spec operation is named as the spec names it, and any other in the spec's style, with nothing of its path in it."""
    listed = _operation_ids(_spec()["paths"])
    served = _operation_ids(app_of(client).openapi()["paths"])

    assert {operation: served.get(operation) for operation in listed} == listed
    assert [name for name in served.values() if not re.fullmatch(r"([A-Z][a-z]+)+", name)] == []

    async def rename_thing() -> None:
        """A door's route function."""

    async def ready(_request: Request) -> Readiness:
        return Readiness(status=ReadinessStatus.ready)

    first, second = APIRouter(prefix="/first"), APIRouter(prefix="/second")
    for router in (first, second):
        router.post("")(rename_thing)
    with pytest.raises(ValueError, match=r"RenameThing: POST /first, POST /second"):
        build_service_app(
            title="two of one name",
            docs_enabled=False,
            audit_enabled=False,
            lifespan=lambda _app: nullcontext(),
            log=logging.getLogger(__name__),
            ready_check=ready,
            max_body_bytes=1024,
            request_deadline_seconds=30.0,
            routers=(first, second),
        )


_SPEC_PREFIX = "/v1/"


def _on_the_spec_surface(routes: set[tuple[str, str]]) -> set[tuple[str, str]]:
    return {(method, path) for method, path in routes if path.startswith(_SPEC_PREFIX)}


def test_the_v1_surface_holds_only_spec_operations(client: TestClient) -> None:
    served = _ops(app_of(client).openapi().get("paths", {}))
    intruders = _on_the_spec_surface(served) - SPEC_ROUTES

    assert not intruders, (
        f"{len(intruders)} rask-only operation(s) are served on the SPEC surface, where a spec client "
        f"meets them:\n  " + "\n  ".join(f"{m} {p}" for m, p in sorted(intruders)) + "\n"
        "Mount them on the management prefix instead."
    )


_PROBLEM_BODY = {"application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}}
#: The probes answer 503 with a body of their own.
_PROBES = frozenset({"/livez", "/readyz"})


def _undeclared_problems(schema: dict[str, Any]) -> list[str]:
    """Each operation with an error of another body, no `default` for the errors it does not list, or no `Retry-After` on 503."""
    offenders: list[str] = []
    for path, item in schema.get("paths", {}).items():
        for method, operation in item.items():
            if method.lower() not in _METHODS:
                continue
            responses = operation.get("responses", {})
            offenders += [
                f"{method.upper()} {path} {status}: {sorted(response['content'])}"
                for status, response in responses.items()
                if (str(status)[0] in "45" or status == "default")
                and response.get("content")
                and response["content"] != _PROBLEM_BODY
                and not (path in _PROBES and status == "503")
            ]
            if "default" not in responses:
                offenders.append(f"{method.upper()} {path}: no default")
            if path not in _PROBES and "Retry-After" not in responses.get("503", {}).get("headers", {}):
                offenders.append(f"{method.upper()} {path}: no 503 naming Retry-After")
    return offenders


def test_every_error_the_catalogs_document_publishes_is_the_problem_body(client: TestClient) -> None:
    document = app_of(client).openapi()

    assert _undeclared_problems(document)[:3] == []
    assert "instance" in document["components"]["schemas"]["ProblemDetails"]["properties"]
