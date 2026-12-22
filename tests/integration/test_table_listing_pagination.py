"""A listing is answered a page at a time, and never more than the catalog's own limit in one page.

The spec sets no maximum, so a larger `limit` is a valid request. It gets a full page and a token for the next one.
"""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from lance_namespace import ListNamespacesResponse

from catalog.api.pagination import MAX_LIST_LIMIT
from catalog.core.pagination import paginate


NAMES = ["lance_catalog$a$one", "lance_catalog$b$two", "lance_catalog$c$three", "lance_catalog$d$four", "lance_catalog$e$five"]


def test_exact_fit_ends_pagination() -> None:
    """The page takes exactly what is left. A token here would send the client round for ever."""
    page, token = paginate(list(NAMES), None, 5)
    assert page == NAMES
    assert token is None


@pytest.mark.parametrize("asked", [pytest.param({"limit": 5 * MAX_LIST_LIMIT}, id="past-the-cap"), pytest.param({}, id="no-limit")])
def test_a_limit_past_the_cap_or_none_is_answered_the_cap_and_a_token_that_continues_it(client: TestClient, fake_ns: MagicMock, asked: dict[str, int]) -> None:
    children = sorted(f"child{i:05d}" for i in range(MAX_LIST_LIMIT + 500))
    fake_ns.list_namespaces.side_effect = lambda _request: ListNamespacesResponse(namespaces=list(children))

    first = client.get("/v1/namespace/lance_catalog$a/list", params=asked)
    assert first.status_code == 200, first.text
    assert first.json()["namespaces"] == children[:MAX_LIST_LIMIT]

    rest = client.get("/v1/namespace/lance_catalog$a/list", params={**asked, "page_token": first.json()["page_token"]})
    assert rest.status_code == 200, rest.text
    assert rest.json()["namespaces"] == children[MAX_LIST_LIMIT:]
    assert rest.json().get("page_token") is None
