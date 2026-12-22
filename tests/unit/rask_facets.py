"""Checks the catalog's own OpenLineage facets against their schemas in `spec/facets/rask/`.

The schemas refer to OpenLineage's by URL. That one is answered from the copy in this repository, so no network is needed.
"""

import json
from pathlib import Path
from typing import Any, Final

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


_REPO = Path(__file__).resolve().parents[2]
_OPENLINEAGE: dict[str, Any] = json.loads((_REPO / "spec" / "openlineage" / "openlineage.io" / "spec" / "2-0-2" / "OpenLineage.json").read_text())
REGISTRY: Registry[Any] = Registry().with_resource(_OPENLINEAGE["$id"], Resource.from_contents(_OPENLINEAGE, default_specification=DRAFT202012))
#: The schema of each facet, by the key an event holds it under.
SCHEMAS: Final[frozendict[str, dict[str, Any]]] = frozendict(
    {
        "rask_lance": json.loads((_REPO / "spec" / "facets" / "rask" / "RaskLanceFacet.json").read_text()),
        "rask_author": json.loads((_REPO / "spec" / "facets" / "rask" / "RaskAuthorFacet.json").read_text()),
    }
)


def rask_facet_errors(event: dict[str, Any]) -> list[str]:
    """What is wrong with the `rask_lance` and `rask_author` facets of the event's run, dataset, inputs and outputs."""
    holders = [event.get("run") or {}, event.get("dataset") or {}, *(event.get("inputs") or []), *(event.get("outputs") or [])]
    errors: list[str] = []
    for bag in (holder.get("facets") or {} for holder in holders):
        for key, schema in SCHEMAS.items():
            if key not in bag:
                continue
            validator = Draft202012Validator(schema, registry=REGISTRY, format_checker=FormatChecker())
            errors += [f"{key}: {error.message}" for error in validator.iter_errors({key: bag[key]})]
            named = bag[key].get("_schemaURL") if isinstance(bag[key], dict) else None
            if not str(named or "").startswith(f"{schema['$id']}#/$defs/"):
                errors.append(f"{key}: _schemaURL {named!r} names no definition of {schema['$id']}")
    return errors
