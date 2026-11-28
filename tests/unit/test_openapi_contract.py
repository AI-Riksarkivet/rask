"""Guard against frontend↔backend schema drift (#24).

The console's API client (`frontend/console/src/lib/api`) generates its TypeScript catalog/lineage types from the committed
``docs/{catalog,lineage}-openapi.json`` specs (``bun run gen:types:catalog``), which ``make openapi`` dumps
from these FastAPI apps. If a route or response model is added/changed but the committed spec isn't
regenerated, the generated frontend types silently lie. This test fails when a committed spec no longer
covers its live app.

To fix a failure: run ``make openapi`` and commit the updated ``docs/*-openapi.json`` (then re-run the
frontend's ``bun run gen:types:catalog`` if the catalog spec changed).

The ``make openapi-check`` CI gate catches the same drift from the other direction.
"""

import importlib
import json
from pathlib import Path

import pytest


_DOCS = Path(__file__).resolve().parents[2] / "docs"
_TS_CLIENT = Path(__file__).resolve().parents[2] / "frontend" / "packages" / "api" / "src" / "generated"


def _string_enums(spec: dict) -> dict[str, list[str]]:
    """Every string enum in a spec's component schemas: a named one keyed by its component's name, one a property
    declares inline by ``Schema.property``.

    Those are the two places the drift lands: a new ``ControlAction`` member widens the ``ControlAction`` component and
    nothing else, and a new member of an enum declared inline widens the property that declares it.
    """
    found: dict[str, list[str]] = {}
    for name, schema in spec.get("components", {}).get("schemas", {}).items():
        declared = {name: schema} | {f"{name}.{prop}": definition for prop, definition in (schema.get("properties") or {}).items()}
        for key, definition in declared.items():
            members = definition.get("enum")
            if members and all(isinstance(m, str) for m in members):
                found[key] = members
    return found


# Both specs are swept in ONE test rather than parametrised, because only the catalog carries string
# enums today — a per-spec vacuity guard would fail on lineage for having nothing to check, and
# dropping the guard would let the whole thing pass on an empty sweep.
#
# THE OTHER HOP IS GATED BY REGENERATION, not here: spec -> generated TypeScript client is `dagger call openapi`
# (`.dagger/openapi.go`), which regenerates the console's API client from the committed specs and diffs it. This file owns
# live app -> committed spec.
_SPECS = [("catalog.main", "catalog-openapi.json", "catalog.ts"), ("lineage.main", "lineage-openapi.json", "lineage.ts")]


@pytest.fixture
def importable_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Just enough environment to construct each app's settings at its import, as `scripts/gen_openapi.py` gives it: the
    placeholders are inert, since no lifespan runs for schema generation. They are this test's alone, restored when it
    ends: written into the process at the module's import, they would reach every test the worker runs after collecting
    this module, and a test that needs them would pass only beside it."""
    for name in ("LANCE_S3_ACCESS_KEY_ID", "LANCE_S3_SECRET_ACCESS_KEY", "RASK_DATABASE_HOST", "RASK_DATABASE_NAME", "RASK_DATABASE_CREDENTIALS_DIR"):
        monkeypatch.setenv(name, "spec")
    monkeypatch.setenv("RASK_DATABASE_ROLE", "rask_catalog")


@pytest.mark.usefixtures("importable_apps")
def test_committed_openapi_contract_covers_every_live_enum_member() -> None:
    """A schema keeps its name while its enum gains a member, which no comparison of schema names can see.

    That is not hypothetical: the five ref-plane ``ControlAction`` members landed on the bus while
    ``docs/catalog-openapi.json`` still lacked them, and the only thing that
    noticed was ``make openapi-check``'s whole-file diff — which a filtered ``pytest tests/unit``
    never runs.
    """
    drifted: dict[str, list[str]] = {}
    swept = 0
    for module, spec, _ in _SPECS:
        live = _string_enums(importlib.import_module(module).app.openapi())
        committed = _string_enums(json.loads((_DOCS / spec).read_text()))
        swept += sum(len(m) for m in live.values())
        for key, members in live.items():
            extra = sorted(set(members) - set(committed.get(key, [])))
            if extra:
                drifted[f"{spec}:{key}"] = extra
    assert swept, "no string enum members were compared — the guard would pass vacuously"
    assert not drifted, f"a committed spec is stale — live-only enum members {drifted}; run 'make openapi'"
