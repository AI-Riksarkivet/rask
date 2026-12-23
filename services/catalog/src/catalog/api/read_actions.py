"""Which actions only read, for the authorization router, the read-only mode and the signing gate.

A Lance Namespace read is a POST (`POST /v1/<object>/{id}/<action>`), so only the route's last segment tells it from a
write.
"""

from typing import Final


#: The actions that read rows, or hand out the means to. `explain_plan` and `analyze_plan` are here because analyze runs
#: its query, and a filter answers a yes or no about the values. `credentials` reads data at its read tier only.
DATA_READ_ACTIONS: Final = frozenset({"query", "count_rows", "credentials", "blobs", "changes", "explain_plan", "analyze_plan"})

#: The actions that read metadata and never rows. `version` is a tag's version (`tags/version`). The lineage actions
#: `upstream`, `downstream` and `provenance` judge every other table they name in their handlers.
META_READ_ACTIONS: Final = frozenset({"describe", "exists", "list", "stats", "size", "version", "tasks", "history", "upstream", "downstream", "provenance"})

#: The management API's reads, each with a rung of its own. The principal search and names are POSTs so that what is
#: searched for stays out of the query string.
MANAGEMENT_READ_ACTIONS: Final = frozenset(
    {"my-permissions", "check", "graph", "preview", "list-objects", "list-users", "expand", "simulate", "search", "names"}
)

#: The route a table's credential is vended on: a read at the read tier and a write at any other, the tier being in the
#: query. Compare the whole route, since a trashed table's reclaim session ends in the same word.
TABLE_VEND_ROUTE: Final = "/management/v1/table/{id}/credentials"

#: Every action that only reads, but for `credentials`, which its tier decides.
READ_ACTIONS: Final = (DATA_READ_ACTIONS | META_READ_ACTIONS | MANAGEMENT_READ_ACTIONS) - {"credentials"}
