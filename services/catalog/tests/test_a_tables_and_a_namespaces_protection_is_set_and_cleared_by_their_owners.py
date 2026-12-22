"""A table's and a namespace's deletion protection is set and cleared by their owners, never by a writer, and read by whoever
sees the object.

A writer may not drop the object, so letting one clear the flag would take away a safety on something only an owner can do.
"""

import logging
from typing import Any

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_LOGGER


#: The Lance Namespace spec's code for a refused caller.
PERMISSION_DENIED = 15
#: alice, who made both objects; dave, a second owner of both; bob, a writer of the table's rows; carol, who may only see both;
#: erin, who holds nothing.
OWNER, CO_OWNER, WRITER, DESCRIBER, STRANGER = "alice", "dave", "bob", "carol", "erin"
#: The protection door of each rung, which answers the flag on GET and sets it on POST.
DOORS = [
    pytest.param("/management/v1/table/lance_catalog$db$t/protection", id="the-table"),
    pytest.param("/management/v1/namespace/lance_catalog$db/protection", id="the-namespace"),
]


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """alice's `lance_catalog$db` and `lance_catalog$db$t`, with dave an owner, bob a writer and carol a describer on `lance_catalog$db`."""
    catalog, alice = governed_catalog, governed_catalog.bearer(OWNER)
    assert catalog.create_in_the_estate(OWNER, "db").status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    created = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    for user, relation in ((CO_OWNER, "owner"), (WRITER, "writer"), (DESCRIBER, "describer")):
        granted = catalog.client.post(
            "/management/v1/namespace/lance_catalog$db/access/grant", json={"user": f"dex~{user}", "relation": relation}, headers=alice
        )
        assert granted.status_code == 200, granted.text
    return catalog


@pytest.mark.parametrize("door", DOORS)
def test_who_may_not_arm_protection_still_reads_it_where_they_see_the_object(estate: Any, door: str, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    """A read is recorded under the relation of a read, so the audit trail never shows it as a change."""
    armed = estate.client.post(door, json={"protected": True}, headers=estate.bearer(OWNER))
    assert armed.status_code == 200, armed.text
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    refused = [estate.client.post(door, json={"protected": False}, headers=estate.bearer(person)) for person in (WRITER, DESCRIBER)]
    read = estate.client.get(door, headers=estate.bearer(DESCRIBER))
    unseen = estate.client.get(door, headers=estate.bearer(STRANGER))

    assert [(answer.status_code, answer.json().get("code")) for answer in (*refused, unseen)] == [(403, PERMISSION_DENIED)] * 3, unseen.text
    assert (read.status_code, read.json()["protected"], read.json()["set_by"]) == (200, True, estate.person(OWNER)), read.text
    asked = [(r.__dict__["audit.subject"], r.__dict__.get("audit.relation", ""), r.__dict__["audit.outcome"]) for r in caplog.records if r.name == AUDIT_LOGGER]
    assert [verdict for verdict in asked if verdict[0] != f"dex~{OWNER}" and verdict[1]] == [
        (f"dex~{WRITER}", "can_set_protection", "deny"),
        (f"dex~{DESCRIBER}", "can_set_protection", "deny"),
        (f"dex~{DESCRIBER}", "can_get_metadata", "allow"),
        (f"dex~{STRANGER}", "can_get_metadata", "deny"),
    ]


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize(
    ("protected", "after"),
    [
        pytest.param(True, (True, CO_OWNER), id="re-arming-names-the-second-owner"),
        pytest.param(False, (False, None), id="another-owner-clears-it"),
    ],
)
def test_another_owner_re_arms_or_clears_it_and_the_read_names_who_armed_it(
    estate: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    door: str,
    protected: bool,
    after: tuple[bool, str | None],
) -> None:
    assert estate.client.post(door, json={"protected": True}, headers=estate.bearer(OWNER)).status_code == 200

    answer = estate.client.post(door, json={"protected": protected}, headers=estate.bearer(CO_OWNER))

    assert (answer.status_code, answer.json()["protected"]) == (200, protected), answer.text
    read = estate.client.get(door, headers=estate.bearer(OWNER))
    flag, armer = after
    assert (read.status_code, read.json()["protected"], read.json().get("set_by")) == (200, flag, armer and estate.person(armer)), read.text
