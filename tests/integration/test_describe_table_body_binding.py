"""`POST /v1/table/{id}/describe` reads the version, the tag and the request for credentials from the body.

The spec puts them there and stock clients send them so. Dropped unread, a client would get no credentials, and the
latest version in place of the one it asked for.
"""

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from catalog.api.dependencies import get_vendor
from tests.app_state import app_of
from tests.vendor_double import RecordingVendor


@pytest.fixture
def vendor(client: TestClient, claim_described: Callable[[str], str]) -> Iterator[RecordingVendor]:
    """A vendor that answers one credential. The table has a row, since a credential is made for the table's uuid."""
    claim_described("lance_catalog$db$t")
    vend = RecordingVendor()
    app_of(client).dependency_overrides[get_vendor] = lambda: vend
    yield vend
    app_of(client).dependency_overrides.pop(get_vendor, None)


def _sent(fake_ns: MagicMock) -> Any:
    """The last describe request the backend was given.

    The first only looks the table up. The door asks again only for a version or the table's uri.
    """
    return fake_ns.describe_table.call_args_list[-1][0][0]


@pytest.mark.parametrize(
    ("flag", "answered", "with_table_uri"),
    [
        pytest.param("with_table_uri", {"is_only_declared": None, "version": None}, True, id="with-table-uri-reaches-the-backend"),
        pytest.param("check_declared", {"is_only_declared": False, "version": None}, False, id="check-declared-is-judged"),
        pytest.param("load_detailed_metadata", {"is_only_declared": False, "version": 1}, False, id="load-detailed-metadata-is-loaded"),
    ],
)
def test_a_body_flag_is_honoured(client: TestClient, fake_ns: MagicMock, flag: str, answered: dict[str, Any], with_table_uri: bool | None) -> None:
    """The three flags the spec puts in the query are allowed in the body too. The door answers two of them itself, so
    only `with_table_uri` reaches the backend."""
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={flag: True, "vend_credentials": False})

    assert resp.status_code == 200, resp.text
    assert {key: resp.json().get(key) for key in answered} == answered
    assert _sent(fake_ns).with_table_uri is with_table_uri


@pytest.mark.parametrize(
    "path",
    [
        "/v1/table/lance_catalog$db$t/describe?version=3",
        "/v1/table/lance_catalog$db$t/describe?vend_credentials=true",
        "/v1/table/lance_catalog$db$t/describe?tag=stable",
        "/v1/table/lance_catalog$db$t/describe?branch=work",
        "/v1/table/lance_catalog$db$t/index/list?limit=2",
        "/v1/table/lance_catalog$db$t/index/list?page_token=abc",
    ],
)
def test_a_query_parameter_the_door_does_not_define_is_refused(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor, path: str) -> None:
    """A version or a page size belongs in the body. Ignored in the query, it would give the caller the latest version or
    the whole list."""
    resp = client.post(path)

    name = path.partition("?")[2].partition("=")[0]
    assert (resp.status_code, resp.json()["code"], name in resp.json()["detail"]) == (400, 13, True), resp.text
    assert (fake_ns.describe_table.called, fake_ns.list_table_indices.called, vendor.calls) == (False, False, [])


def test_an_absent_body_field_does_not_clobber_its_query_value(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    # The parsed body holds a default of False for a flag it did not carry, which must not replace the query's value.
    resp = client.post("/v1/table/lance_catalog$db$t/describe?with_table_uri=true", json={"version": 1})
    assert resp.status_code == 200, resp.text
    sent = _sent(fake_ns)
    assert (sent.version, sent.with_table_uri) == (1, True)


def test_a_tag_and_a_version_together_are_refused(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={"tag": "stable", "version": 2})
    assert resp.status_code == 400, resp.text


def test_a_non_main_branch_is_refused_rather_than_answered_off_main(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    # The backend's describe knows only main. The branch name is well formed, so the spec's code is 0, Unsupported, and not
    # 13, InvalidInput.
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={"branch": "dev"})
    assert resp.status_code == 406, resp.text
    assert resp.json()["code"] == 0, resp.text
    assert "branch" in resp.text
