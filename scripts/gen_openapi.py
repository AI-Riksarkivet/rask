#!/usr/bin/env python
"""Write `docs/<service>-openapi.json` from each REST service's FastAPI app (`make openapi`).

CI fails when a committed spec differs from the routes. The environment set below only lets `Settings` be built at
import: no app starts, so nothing is dialled.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Any


_ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("LANCE_S3_ACCESS_KEY_ID", "spec")
os.environ.setdefault("LANCE_S3_SECRET_ACCESS_KEY", "spec")
os.environ.setdefault("RASK_DATABASE_HOST", "spec")
os.environ.setdefault("RASK_DATABASE_NAME", "spec")
os.environ.setdefault("RASK_DATABASE_CREDENTIALS_DIR", "spec")
os.environ.setdefault("RASK_DATABASE_ROLE", "rask_catalog")

_DOCS = _ROOT / "docs"

#: The module that holds each `app`, and the file its spec is written to.
_SERVICES = [
    ("catalog.main", "catalog-openapi.json"),
]


def _dump(app: Any, path: Path) -> int:
    """Write the app's spec to `path` and return how many paths it holds. An interrupted run leaves the old file whole."""
    spec = app.openapi()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False) as staged:
        staged.write(json.dumps(spec, indent=2, sort_keys=True) + "\n")
    staged_path = Path(staged.name)
    staged_path.chmod(0o644)  # a temporary file is created 0600
    staged_path.replace(path)
    return len(spec.get("paths", {}))


def main() -> None:
    import importlib

    for module_path, filename in _SERVICES:
        app = importlib.import_module(module_path).app
        count = _dump(app, _DOCS / filename)
        print(f"wrote docs/{filename} ({count} paths)")


if __name__ == "__main__":
    main()
