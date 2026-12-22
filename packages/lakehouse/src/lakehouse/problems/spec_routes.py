"""The Lance Namespace spec's routes and the error statuses it lists for each, which the published schema declares.

No image carries the spec, so its table is committed here. It must match `lance_docs/ns_catalog/spec.yaml`: change it only
with that file. Path parameters are written `{}`, since only a route's shape has to agree with the spec.
"""

import re
from typing import Final


__all__ = ["SPEC_ERROR_STATUSES", "SPEC_ROUTES", "UNSUPPORTED_STATUS", "is_spec_route", "structural"]

#: The spec's status for an unsupported operation. Any operation may answer it, for a field or feature the catalog does not
#: serve, though the spec lists it on few.
UNSUPPORTED_STATUS: Final = "406"

#: The error statuses the spec lists for each operation, by method and path as `structural` writes it.
SPEC_ERROR_STATUSES: Final[frozendict[tuple[str, str], frozenset[str]]] = frozendict(
    {
        ("POST", "/v1/materialized_view/{}/create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/materialized_view/{}/refresh"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/namespace/{}/create"): frozenset({"400", "401", "403", "404", "406", "409", "503", "5XX"}),
        ("POST", "/v1/namespace/{}/describe"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/namespace/{}/drop"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/namespace/{}/exists"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("GET", "/v1/namespace/{}/list"): frozenset({"400", "401", "403", "404", "406", "503", "5XX"}),
        ("GET", "/v1/namespace/{}/table/list"): frozenset({"400", "401", "403", "404", "406", "503", "5XX"}),
        ("GET", "/v1/table"): frozenset({"400", "401", "403", "503", "5XX"}),
        ("POST", "/v1/table/batch-commit"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/version/batch-create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/add_columns"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/alter_columns"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/analyze_plan"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/backfill_column"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/branches/create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/branches/delete"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/branches/list"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/count_rows"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/create_index"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/create_scalar_index"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/declare"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/delete"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/deregister"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/describe"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/drop"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/drop_columns"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/exists"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/explain_plan"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/index/list"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/index/{}/drop"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/index/{}/stats"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/insert"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/merge_insert"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/query"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/register"): frozenset({"400", "401", "403", "404", "406", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/rename"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/restore"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/schema_metadata/update"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/stats"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/tags/create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/tags/delete"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/tags/list"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/tags/update"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/tags/version"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/update"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/update_field_metadata"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/version/create"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/table/{}/version/delete"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/version/describe"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/table/{}/version/list"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
        ("POST", "/v1/transaction/{}/alter"): frozenset({"400", "401", "403", "404", "409", "503", "5XX"}),
        ("POST", "/v1/transaction/{}/describe"): frozenset({"400", "401", "403", "404", "503", "5XX"}),
    }
)

#: Every operation of the spec.
SPEC_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset(SPEC_ERROR_STATUSES)


def structural(path_format: str) -> str:
    """`path_format` with each path parameter written `{}`."""
    return re.sub(r"\{[^}]+\}", "{}", path_format)


def is_spec_route(method: str, path_format: str) -> bool:
    """Whether the spec defines this operation.

    `path_format` is the route's pattern, never the URL of a request, which holds real ids and matches nothing. An empty one
    is `False`.
    """
    if not path_format:
        return False
    return (method.upper(), structural(path_format)) in SPEC_ROUTES
