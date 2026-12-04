"""A table's and a namespace's deletion protection is set and cleared by their owners, never by a writer (#73, [[LH-055]]).

Protection is a statement about the object's destruction, so its door clears the drop's own bar: a writer who could arm
or clear it would disarm a safety that guards a destruction they could never perform. The table and namespace doors
each ask `can_set_protection`, a computed userset over `owner`. The flag is a column of the object's own row in the
catalog's database (ADR 0230 §1), and the read names who armed it last until it is cleared.

Against the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a store of the test's
own ([[LH-235]]): alice makes `lance_catalog$db` and `lance_catalog$db$t` through their doors, so she owns both, and
grants dave `owner` on `lance_catalog$db`, which reaches the table beneath it, and bob `writer` there, the rung that
writes the table's rows.
"""

import logging
from typing import Any

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_LOGGER


#: The Lance Namespace spec's code for a refused caller (`lance_docs/ns_catalog/spec.yaml`).
PERMISSION_DENIED = 15
#: alice, who made both objects; dave, a second owner of both; bob, a writer of the table's rows.
OWNER, CO_OWNER, WRITER = "alice", "dave", "bob"
#: The protection door of each rung, which answers the flag on GET and sets it on POST.
DOORS = [
    pytest.param("/management/v1/table/lance_catalog$db$t/protection", id="the-table"),
    pytest.param("/management/v1/namespace/lance_catalog$db/protection", id="the-namespace"),
]


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """alice's `lance_catalog$db` and `lance_catalog$db$t`, with dave an owner and bob a writer on `lance_catalog$db`."""
    catalog, alice = governed_catalog, governed_catalog.bearer(OWNER)
    assert catalog.create_in_the_estate(OWNER, "db").status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    created = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=rows, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    for user, relation in ((CO_OWNER, "owner"), (WRITER, "writer")):
        granted = catalog.client.post(
            "/management/v1/namespace/lance_catalog$db/access/grant", json={"user": f"dex~{user}", "relation": relation}, headers=alice
        )
        assert granted.status_code == 200, granted.text
    return catalog


@pytest.mark.parametrize("door", DOORS)
def test_a_writer_is_refused_arming_protection(estate: Any, door: str, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    """The trail records the relation and not the route, so the owner's read of the flag is asked on a relation of its
    own, `can_get_protection`: a read is never recorded as an arming ([[LH-585]])."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    answer = estate.client.post(door, json={"protected": True}, headers=estate.bearer(WRITER))

    assert (answer.status_code, answer.json().get("code")) == (403, PERMISSION_DENIED), answer.text
    read = estate.client.get(door, headers=estate.bearer(OWNER))
    assert (read.status_code, read.json()["protected"]) == (200, False), read.text
    asked = [(r.__dict__["audit.subject"], r.__dict__.get("audit.relation", ""), r.__dict__["audit.outcome"]) for r in caplog.records if r.name == AUDIT_LOGGER]
    assert [verdict for verdict in asked if "protection" in verdict[1]] == [
        (f"dex~{WRITER}", "can_set_protection", "deny"),
        (f"dex~{OWNER}", "can_get_protection", "allow"),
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
