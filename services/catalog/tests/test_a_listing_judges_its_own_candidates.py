"""A listing judges each item it would answer, and fills its page from those the caller may see.

A grant on one child opens the listing of its container, so opening it says nothing about the other children. OpenFGA's
own list of what the caller reaches cannot decide them: it stops at 1,000 objects or at its deadline without saying so.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from lance_namespace import RegisterTableRequest, connect
from openfga_sdk import OpenFgaClient
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models.list_objects_response import ListObjectsResponse

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.governed.fga_resilience import expect_list_deadline
from tests import seeding
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


#: The spec's ServiceUnavailable.
SERVICE_UNAVAILABLE = 17
_ROWS = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))


def _ok(catalog: Any, path: str, caller: str = "alice", **kwargs: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and the request's keywords
    method = catalog.client.get if path.endswith("/list") else catalog.client.post
    answer = method(path, headers={**catalog.bearer(caller), **kwargs.pop("headers", {})}, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
    return answer.json()


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's `lance_catalog$db` holding `a`, `b`, `c` and `hidden`, of which bob reads all but `hidden`.

    bob is granted 1,500 tables elsewhere first, so an OpenFGA list cut at its ceiling would hold those and none of these.
    """
    assert governed_catalog.create_in_the_estate("alice", "db").status_code == 200
    for table in ("a", "b", "c", "hidden"):
        _ok(governed_catalog, f"/v1/table/lance_catalog$db${table}/create", content=_ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    governed_catalog.store.write(*((governed_catalog.person("bob"), "reader", f"table:{uuid.uuid4()}") for _ in range(1500)))
    for table in ("a", "b", "c"):
        _ok(governed_catalog, f"/management/v1/table/lance_catalog$db${table}/access/grant", json={"user": "dex~bob", "relation": "reader"})
    return governed_catalog


def test_a_page_counts_only_the_tables_the_caller_can_read(estate: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    """Each page audits how many candidates it judged and how many it served, so a hidden table shows on the trail unnamed."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    first = _ok(estate, "/v1/namespace/lance_catalog$db/table/list", caller="bob", params={"limit": 2})
    rest = _ok(estate, "/v1/namespace/lance_catalog$db/table/list", caller="bob", params={"limit": 2, "page_token": first.get("page_token") or ""})

    assert (first["tables"], rest["tables"], rest.get("page_token")) == (["a", "b"], ["c"], None)
    pages = [r.__dict__ for r in caplog.records if r.name == AUDIT_LOGGER and r.__dict__["audit.action"] == "authz_listing"]
    assert [(r["audit.subject"], r["audit.judged"], r["audit.served"]) for r in pages] == [("dex~bob", 2, 2), ("dex~bob", 2, 1)]


def test_a_table_no_uuid_identifies_is_left_out_of_the_estate_listing_for_every_caller(estate: Any, tmp_path: Path) -> None:  # noqa: ANN401
    # A `__manifest` row at a location no table's row holds, written past the doors. It must not fail the whole listing.
    connect("dir", {"root": str(tmp_path)}).register_table(RegisterTableRequest(id=["lance_catalog", "db", "lost"], location="held"))

    answers = {caller: estate.client.get("/v1/table", headers=estate.bearer(caller)) for caller in ("alice", "bob")}

    assert {caller: (answer.status_code, answer.json().get("tables")) for caller, answer in answers.items()} == {
        "alice": (200, ["lance_catalog$db$a", "lance_catalog$db$b", "lance_catalog$db$c", "lance_catalog$db$hidden"]),
        "bob": (200, ["lance_catalog$db$a", "lance_catalog$db$b", "lance_catalog$db$c"]),
    }


def test_a_grantee_of_one_namespace_does_not_see_its_sibling(estate: Any) -> None:  # noqa: ANN401
    for child in ("seen", "sibling"):
        _ok(estate, f"/v1/namespace/lance_catalog$db${child}/create", json={})
    _ok(estate, "/management/v1/namespace/lance_catalog$db$seen/access/grant", json={"user": "dex~carol", "relation": "reader"})

    listed = _ok(estate, "/v1/namespace/lance_catalog$db/list", caller="carol")

    assert listed["namespaces"] == ["seen"]


@pytest.mark.parametrize(
    ("caller", "shown"),
    [
        pytest.param("bob", ["lance_catalog"], id="a-reader-of-tables-in-the-estates-warehouse-sees-it-alone"),
        pytest.param("dave", ["acme-wh"], id="a-reader-of-a-registered-warehouse-sees-it-alone"),
        pytest.param("erin", [], id="a-caller-holding-nothing-sees-no-warehouse"),
    ],
)
def test_the_root_lists_exactly_the_warehouses_its_caller_may_see(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    caller: str,
    shown: list[str],
) -> None:
    """The root's children are the estate's own warehouse and each registered one, `acme-wh` and `beta-wh`. dave reads the
    first of those two."""
    for warehouse in ("acme-wh", "beta-wh"):
        seeding.put_warehouse(catalog_database.url, {"id": warehouse, "project": "acme"})
    estate.store.write((estate.person("dave"), "reader", "warehouse:acme-wh"))

    listed = _ok(estate, "/v1/namespace/$/list", caller=caller)

    assert listed["namespaces"] == shown


async def _cut_at_the_deadline(*_args: Any, **_kwargs: Any) -> ListObjectsResponse:  # noqa: ANN401 — the SDK call's own arguments
    await asyncio.sleep(0.05)
    return ListObjectsResponse(objects=[])


async def _unanswered(*_args: Any, **_kwargs: Any) -> ListObjectsResponse:  # noqa: ANN401 — the SDK call's own arguments
    raise ApiException(status=503, reason="Service Unavailable")


@pytest.mark.parametrize("listing", [pytest.param(_cut_at_the_deadline, id="cut-at-the-deadline"), pytest.param(_unanswered, id="unanswered")])
def test_the_root_is_unanswered_and_not_short_when_openfgas_list_is_not_whole(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    listing: Callable[..., Awaitable[ListObjectsResponse]],
) -> None:
    """OpenFGA's ListObjects (v1.18.3) answers what it found once its deadline passes, with no sign that it stopped. dave
    reads one warehouse, and without a whole list nothing says that they see nothing in the other."""
    seeding.put_warehouse(catalog_database.url, {"id": "acme-wh", "project": "acme"})
    estate.store.write((estate.person("dave"), "reader", "warehouse:acme-wh"))
    expect_list_deadline(app_of(estate.client).state.fga, 0.05)
    monkeypatch.setattr(OpenFgaClient, "list_objects", listing)

    listed = estate.client.get("/v1/namespace/$/list", headers=estate.bearer("dave"))

    assert (listed.status_code, listed.json().get("code"), listed.json().get("namespaces")) == (503, SERVICE_UNAVAILABLE, None), listed.text
