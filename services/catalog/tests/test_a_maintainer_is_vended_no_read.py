"""A maintainer holding no reader grant is vended no read credential, and the maintainer doors refuse a writer.

A read credential reaches every object of the table, so one vended to a maintainer would be a read no `reader` grant gave.
The vendor records every call, since a credential minted and then discarded is still a grant at the store.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from catalog.api.dependencies import get_vendor
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests.governed_catalog import ROWS
from tests.vendor_double import RecordingVendor


#: The Lance Namespace spec's PermissionDenied code (`spec.yaml`).
PERMISSION_DENIED = 15


@pytest.fixture
def maintained(governed_catalog: Any) -> Iterator[tuple[Any, RecordingVendor]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's `lance_catalog$db$t`, bob a maintainer on it and nothing else, and the recording vendor."""
    catalog = governed_catalog
    vendor = RecordingVendor()
    catalog.client.app.dependency_overrides[get_vendor] = lambda: vendor
    alice = catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    created = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=ROWS, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    granted = catalog.client.post("/management/v1/table/lance_catalog$db$t/access/grant", json={"user": "dex~bob", "relation": "maintainer"}, headers=alice)
    assert granted.status_code == 200, granted.text
    yield catalog, vendor
    catalog.client.app.dependency_overrides.pop(get_vendor, None)


def test_a_maintainer_holding_no_reader_grant_is_refused_a_read_vend(maintained: tuple[Any, RecordingVendor]) -> None:
    catalog, vendor = maintained

    refused = catalog.client.post("/management/v1/table/lance_catalog$db$t/credentials", headers=catalog.bearer("bob"))

    assert (refused.status_code, refused.json().get("code")) == (403, PERMISSION_DENIED), refused.text
    assert vendor.calls == []


def test_the_maintainer_doors_answer_a_maintainer_and_refuse_a_writer(maintained: tuple[Any, RecordingVendor]) -> None:
    catalog, _ = maintained
    granted = catalog.client.post(
        "/management/v1/table/lance_catalog$db$t/access/grant", json={"user": "dex~carol", "relation": "writer"}, headers=catalog.bearer("alice")
    )
    assert granted.status_code == 200, granted.text
    doors = {"maintenance/disarm": None}

    answered = {
        (who, door): catalog.client.post(f"/management/v1/table/lance_catalog$db$t/{door}", json=body, headers=catalog.bearer(who)).status_code
        for who in ("bob", "carol")
        for door, body in doors.items()
    }

    assert answered == {
        ("bob", "maintenance/disarm"): 200,
        ("carol", "maintenance/disarm"): 403,
    }
