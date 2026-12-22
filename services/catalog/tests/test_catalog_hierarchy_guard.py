"""The shape a request's names must have before any door acts."""

import pytest
from lance_namespace import InvalidInputError

from catalog.api.authz import request_reads


DELIM = "$"


def test_a_rename_to_a_name_directly_under_the_warehouse_is_refused() -> None:
    """Such a table would have no namespace. The refusal names the shape that would work."""
    with pytest.raises(InvalidInputError, match=rf"the new name is acme-wh\{DELIM}<namespace>\{DELIM}<table>"):
        request_reads.require_rename_within_its_warehouse(["acme-wh", "bronze", "pages"], ["acme-wh", "pages"])


def test_a_control_plane_id_cannot_end_in_a_newline() -> None:
    """A regex's `$` also matches just before a trailing newline.

    The id becomes an OpenFGA object id, which may hold no whitespace: a project let through here would be recorded and
    then get no grants.
    """
    from lakehouse.naming import CONTROL_ID_RE

    assert CONTROL_ID_RE.match("acme") is not None
    assert CONTROL_ID_RE.match("acme\n") is None
    assert CONTROL_ID_RE.match("acme\nevil") is None
