"""Interactive API docs must be OFF unless a deployment asks for them.

open_fastapi-audit — "/docs and /openapi.json are on in production for every served app, and the
public front door serves an unauthenticated aggregated Swagger of the whole estate at /api/docs".

TWO DEFECTS, and the second is the one that made the first survive.

**The apps.** Four entrypoints — the gateway and three clients' apps — construct `FastAPI(...)` with no
`docs_url`/`openapi_url` at all, so FastAPI's defaults stand and `/docs`, `/redoc` and `/openapi.json`
are served.

**The default.** Catalog, lineage, medallion and maintenance DO carry a `docs_enabled` flag — and it
defaults to `True`, with no deployment path setting it: `grep -rn DOCS chart/ .docker/ scripts/`
matches nothing but an unrelated `_DOCS = _ROOT / "docs"`. A flag nobody sets is the default, and a
security default that every deployment must remember to turn OFF is one nobody turns off.

So the gate asserts the CLOSED default, not the presence of a knob. With no docs env var set — which
is precisely how the chart deploys today — every app must answer nothing at all.

What leaks is a route table, parameter names and request/response schemas rather than data: every
documented route stays individually auth-gated. That is why the audit grades this medium. The gateway
half is the sharp end, because `chart/templates/ingress.yaml` publishes `/api` and the gateway's
catch-all serves `{prefix}/openapi.json` by fanning out to every backend it fronts — ten sequential
upstream fetches at a 10 s timeout, to an unauthenticated caller, which is an amplification lever as
well as a disclosure.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]

#: Every lakehouse entrypoint, as (import path, expression yielding the app): a gate covering some of the apps is how
#: three of them stayed ungated while four siblings carried a flag. A client's app is its own suite's to gate.
ENTRYPOINTS: list[tuple[str, str]] = [
    ("catalog.main", "app"),
    ("lineage.main", "app"),
    ("maintenance.worker", "app"),
]

#: The setting that opts each entrypoint's docs in, as its chart value `docs.enabled` renders it. Maintenance's worker
#: serves its probes alone and has no such setting.
DOCS_FLAGS = {"catalog.main": "LANCE_REST_DOCS", "lineage.main": "LINEAGE_DOCS"}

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
    """Import one app in a CLEAN process under ``flags``, and report what its three doc paths answer and which schema
    URL each page names.

    A subprocess per app, deliberately. These modules build settings at import time from
    `os.environ`, several via `lru_cache`, so importing fourteen of them into one interpreter would
    let the first import's environment decide the rest — and this gate is precisely about what the
    environment does. Isolation is the assertion.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        # Strip every docs opt-in so the DEFAULT is what gets measured. A developer with docs turned
        # on in their shell must not be able to turn this gate green.
        if not (k.endswith("_DOCS") or k == "RASK_DOCS")
    }
    # Inert credentials, because some apps validate required settings at IMPORT time and would other-
    # wise never reach their FastAPI constructor. Without these the probe reports an unimportable app
    # rather than an ungated one — which is how the catalog's real state stayed unmeasured on the
    # first run of this gate. Nothing here connects to anything.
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
    """A page served at `<prefix>/docs` behind a route that rewrites or strips the prefix must fetch `<prefix>/openapi.json`,
    and the app does not know the prefix: a schema URL relative to the page is right behind any route and with none, where
    one rooted at `/` asks the edge's origin for a path no rule publishes and the page renders empty."""
    answered = _docs(module, expr, {DOCS_FLAGS[module]: "true"})

    assert answered == {
        "status": {"/docs": 200, "/redoc": 200, "/openapi.json": 200},
        "schema": {"/docs": "openapi.json", "/redoc": "openapi.json"},
    }
