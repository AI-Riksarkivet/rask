"""A service serves `/docs`, `/redoc` and `/openapi.json` only when a setting asks for it.

They list every route and schema to a caller who has not signed in.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]

#: The module of every service and the expression that gives its app. A new service must be added here.
ENTRYPOINTS: list[tuple[str, str]] = [
    ("catalog.main", "app"),
    ("maintenance.worker", "app"),
]

#: The setting that turns a service's docs on. Maintenance serves only its probes and has none.
DOCS_FLAGS = {"catalog.main": "LANCE_REST_DOCS"}

_PROBE = """
import importlib, json, re
from fastapi.testclient import TestClient
mod = importlib.import_module({module!r})
client = TestClient(eval({expr!r}, {{"m": mod, **vars(mod)}}))
answers = {{path: client.get(path) for path in ("/docs", "/redoc", "/openapi.json")}}
names = {{"/docs": r"url: '([^']*)'", "/redoc": r'spec-url="([^"]*)"'}}
print(json.dumps({{
    "status": {{path: answer.status_code for path, answer in answers.items()}},
    "schema": {{path: (re.search(pattern, answers[path].text) or [None, None])[1] for path, pattern in names.items()}},
}}))
"""


def _docs(module: str, expr: str, flags: dict[str, str]) -> dict[str, dict[str, object]]:
    """What the three paths answer, and the schema URL each page names, with `flags` in the environment.

    The app gets a process of its own, because it reads its settings while it is imported.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        # A developer may have docs turned on in their shell.
        if not (k.endswith("_DOCS") or k == "RASK_DOCS")
    }
    # The catalog cannot be imported without these settings. Nothing connects to them.
    env |= flags | {
        "LANCE_S3_ACCESS_KEY_ID": "gate",
        "LANCE_S3_SECRET_ACCESS_KEY": "gate",
        "RASK_S3_ACCESS_KEY_ID": "gate",
        "RASK_S3_SECRET_ACCESS_KEY": "gate",
        "RASK_DATABASE_HOST": "gate",
        "RASK_DATABASE_NAME": "gate",
        "RASK_DATABASE_CREDENTIALS_DIR": "gate",
        "RASK_DATABASE_ROLE": "rask_catalog",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE.format(module=module, expr=expr)],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        timeout=180,
    )
    if proc.returncode != 0:
        pytest.fail(f"{module} could not be imported for the docs gate:\n{proc.stderr[-2000:]}")
    return dict(__import__("json").loads(proc.stdout.strip().splitlines()[-1]))


@pytest.mark.parametrize(("module", "expr"), ENTRYPOINTS, ids=[m for m, _ in ENTRYPOINTS])
def test_the_app_serves_no_docs_by_default(module: str, expr: str) -> None:
    served = {path: status for path, status in _docs(module, expr, {})["status"].items() if status != 404}
    assert not served, (
        f"{module} answers {served} with no docs flag set — which is how the chart deploys it. "
        f"Interactive docs and the OpenAPI schema must be opt-IN: served only while the service's docs_enabled setting is true"
    )


@pytest.mark.parametrize(("module", "expr"), [(m, e) for m, e in ENTRYPOINTS if m in DOCS_FLAGS], ids=list(DOCS_FLAGS))
def test_an_opted_in_docs_page_names_its_schema_beside_itself(module: str, expr: str) -> None:
    """The page may be reached under a prefix that the app does not know, such as `/api/catalog/docs`.

    A schema URL that starts with `/` would lose the prefix, and the page would stay empty.
    """
    answered = _docs(module, expr, {DOCS_FLAGS[module]: "true"})

    assert answered == {
        "status": {"/docs": 200, "/redoc": 200, "/openapi.json": 200},
        "schema": {"/docs": "openapi.json", "/redoc": "openapi.json"},
    }
