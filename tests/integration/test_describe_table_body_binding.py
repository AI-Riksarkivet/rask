"""``POST /v1/table/{id}/describe`` must accept the spec's request BODY.

The Lance Namespace spec (``lance_docs/ns_catalog/spec.yaml``, ``lance_docs/ns_catalog/catalog/rest/index.md`` §DescribeTable)
puts only ``with_table_uri`` / ``load_detailed_metadata`` / ``check_declared`` in the query; ``version``,
``tag`` and ``vend_credentials`` travel in a ``DescribeTableRequest`` BODY, and the generated client
(``lance_namespace_urllib3_client.api.table_api._describe_table_serialize``) sends them that way. The route
bound all six as bare scalars, so FastAPI made every one a QUERY param and the body was dropped on the
floor: a stock client calls ``namespace.describe_table(DescribeTableRequest(id=...))`` and merges
``describe_response.storage_options``, so a spec-conformant client got a location and NO credentials, and any
version pin read latest instead.
"""

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from catalog.api.dependencies import get_vendor
from tests.app_state import app_of
from tests.vendor_double import RecordingVendor


#: What the describe door answers for `tests.vendor_double.VENDED`: its storage options, AWS proper so no endpoint, its signing pinned on, and
#: its expiry inside them.
_VENDED_OPTIONS = {
    "aws_access_key_id": "AK",
    "aws_secret_access_key": "SK",
    "aws_session_token": "ST",
    "aws_region": "us-east-1",
    "allow_http": "false",
    "aws_virtual_hosted_style_request": "false",
    "aws_provider_scheme": "token",
    "aws_skip_signature": "false",
    "expires_at_millis": "1",
}


@pytest.fixture(autouse=True)
def _version_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the version-existence check.

    `describe` opens the pinned dataset when a `version` is named, so that `?version=9999` on a two-version table answers
    spec error 11 rather than confirming every number a caller tries. These tests pin versions the one-version table the
    double describes does not hold, so every pinned case would answer 404 before the body binding under test is reached.
    Stubbing the check keeps this file about the one thing it is for: which channel the fields are read from. The check
    itself is driven against a real dataset by
    `tests/e2e-py/test_track_a_acceptance.py::test_describe_refuses_a_branch_on_both_channels_and_an_impossible_version`.
    """
    from catalog.api.v1.endpoints import tables

    monkeypatch.setattr(tables, "open_resolved_dataset_unchecked", lambda *a, **k: MagicMock())


@pytest.fixture
def vendor(client: TestClient, claim_described: Callable[[str], str]) -> Iterator[RecordingVendor]:
    """A vendor answering one credential, for the real table the double describes, whose location's claim records its uuid,
    as a credential is scoped by it (ADR 0173 §6)."""
    claim_described("lance_catalog$db$t")
    vend = RecordingVendor()
    app_of(client).dependency_overrides[get_vendor] = lambda: vend
    yield vend
    app_of(client).dependency_overrides.pop(get_vendor, None)


def _sent(fake_ns: MagicMock) -> Any:
    """The DescribeTableRequest the backend was handed last.

    The first is the resolution every door acts on (ADR 0173 §7, [[LH-530]]), which names the table and nothing the
    body carries. The route answers a plain describe from it ([[LH-611]]), and describes again only for what the
    resolution did not ask: a version, or the table's uri.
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
def test_a_body_flag_is_honoured(
    client: TestClient, fake_ns: MagicMock, monkeypatch: pytest.MonkeyPatch, flag: str, answered: dict[str, Any], with_table_uri: bool | None
) -> None:
    """The three fields the spec puts in the query are legal in the body too, for a non-REST client.

    The table is the one-version dataset ``client`` describes. Whether it holds a version, and its detailed metadata,
    are the door's own to answer ([[LH-528]]), so those two flags never reach the backend.
    """
    from catalog.api.v1.endpoints import tables
    from catalog.core import namespace

    monkeypatch.setattr(tables, "open_resolved_dataset_unchecked", namespace.open_resolved_dataset_unchecked)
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
    """The spec gives ``describe`` three query parameters and ``index/list`` none; a pin or a page size rides the body.
    One sent in the query is refused by name, where dropping it unread would answer for the latest version or the whole listing."""
    resp = client.post(path)

    name = path.partition("?")[2].partition("=")[0]
    assert (resp.status_code, resp.json()["code"], name in resp.json()["detail"]) == (400, 13, True), resp.text
    assert (fake_ns.describe_table.called, fake_ns.list_table_indices.called, vendor.calls) == (False, False, [])


def test_an_absent_body_field_does_not_clobber_its_query_value(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    # A body carrying only `version` must not reset `with_table_uri`/`check_declared` to the model's
    # False defaults — presence in the JSON is what decides, not the parsed model's value.
    resp = client.post("/v1/table/lance_catalog$db$t/describe?with_table_uri=true", json={"version": 2})
    assert resp.status_code == 200, resp.text
    sent = _sent(fake_ns)
    assert (sent.version, sent.with_table_uri) == (2, True)


def test_a_tag_and_a_version_together_are_refused(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={"tag": "stable", "version": 2})
    assert resp.status_code == 400, resp.text


def test_a_matching_body_id_is_accepted(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={"id": ["lance_catalog", "db", "t"]})
    assert resp.status_code == 200, resp.text


def test_a_non_main_branch_is_refused_rather_than_answered_off_main(client: TestClient, fake_ns: MagicMock, vendor: RecordingVendor) -> None:
    # The body carries a `branch` this door cannot honour: the native describe takes no branch selector and
    # the branch-aware read lives in the dataplane. Answering off main anyway would hand a caller who pinned
    # a branch a confident, wrong answer — the failure mode the refusal exists to prevent — so this must
    # stay a refusal and not drift back into a silent success.
    #
    # 406 `Unsupported` (spec code 0), NOT 400 `InvalidInput` (13), and the change is a correction rather
    # than a relaxation: fifteen sibling doors already answered 0 for this exact condition via
    # `refuse_a_branch_this_door_cannot_honour`, and the spec decides which is right —
    # `lance_docs/ns_catalog/spec.yaml:2412` defines 0 as "Operation not supported by this backend" and
    # `:2425` defines 13 as "Malformed request or invalid parameters". A well-formed branch name this
    # backend does not serve is the first. Clients dispatch on these codes, so one door disagreeing with
    # fifteen about what KIND of thing happened was a contract defect. The refusal itself is unchanged.
    resp = client.post("/v1/table/lance_catalog$db$t/describe", json={"branch": "dev"})
    assert resp.status_code == 406, resp.text
    assert resp.json()["code"] == 0, resp.text
    assert "branch" in resp.text
