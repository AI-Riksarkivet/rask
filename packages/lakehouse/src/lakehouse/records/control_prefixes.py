"""The segments on a store that hold the estate's own state, never a table's bytes ([[LH-532]]): each spelled here once.

One set, read by every plane that judges a path: the catalog's destructive drop refuses a location crossing one
(``catalog.services.tables.destroy``), the maintenance purge refuses a trash record whose location crosses one
(``maintenance.services.purge``), and discovery never descends into one (``maintenance.services.discovery``). A
location crossing a control prefix names the namespace backend's index or a staging area, so a delete there destroys
the estate's own state, and a walk into one costs round trips and records coverage gaps that block the purge's
clean-report gate.

Every record the catalog keeps is a row of its database (ADR 0230), so the store holds no record of the catalog's own:
what is left is what the namespace backend and a distributed write put there.
"""

from typing import Final


__all__ = ["CONTROL_PREFIXES", "NAMESPACE_INDEX", "STAGING"]


#: The namespace backend's own index of a root: a Lance dataset, not a record (``lance-dir.md``).
NAMESPACE_INDEX: Final = "__manifest"
#: Where a distributed write lands its output before the merge that converges it into the tier.
STAGING: Final = "_staging"

CONTROL_PREFIXES: Final[frozenset[str]] = frozenset({NAMESPACE_INDEX, STAGING})
"""Every segment that holds the estate's own state, which no table's location crosses."""
