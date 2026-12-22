"""The path segments on a store that hold the estate's own state and never a table's bytes.

Refuse to delete at a location that crosses one, and never walk into one when looking for tables.
"""

from typing import Final


__all__ = ["CONTROL_PREFIXES", "NAMESPACE_INDEX", "STAGING"]


#: The namespace backend's index of a root, itself a Lance dataset.
NAMESPACE_INDEX: Final = "__manifest"
#: Where a distributed write puts its output before the merge.
STAGING: Final = "_staging"

CONTROL_PREFIXES: Final[frozenset[str]] = frozenset({NAMESPACE_INDEX, STAGING})
"""Every such segment. No table's location crosses one."""
