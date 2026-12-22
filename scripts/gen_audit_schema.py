#!/usr/bin/env python
"""Write `docs/audit-records.schema.json` from the audit record's models (`make audit-schema`).

CI fails when the committed document differs from the models.
"""

import json
from pathlib import Path

from lakehouse.governed.audit_records import audit_schema


_DOCUMENT = Path(__file__).resolve().parents[1] / "docs" / "audit-records.schema.json"


def main() -> None:
    schema = audit_schema()
    _DOCUMENT.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    print(f"wrote docs/{_DOCUMENT.name} ({len(schema['oneOf'])} actions)")


if __name__ == "__main__":
    main()
