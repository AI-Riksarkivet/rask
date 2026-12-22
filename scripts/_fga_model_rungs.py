"""An OpenFGA authorization model as one sorted `type#relation` line per relation."""

from typing import Any


def rungs(model: dict[str, Any]) -> list[str]:
    return sorted(f"{t['type']}#{relation}" for t in model.get("type_definitions", []) for relation in (t.get("relations") or {}))
