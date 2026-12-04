"""A write credential may only be vended for a branch the table actually has.

[[LH-056]]. The vend door takes `branch` as caller-chosen input and narrows the grant to
`<table>/tree/<branch>/*` — the isolation the `tree/` layout exists to give. What it never did is
check that the branch is one of the table's: `build_session_policy` guards `*`, `?` and `..` and joins
the rest verbatim, deliberately, because the format allows `/` inside a branch name to make a logical
subdirectory. So a shape rule cannot answer this and a LOOKUP has to.

WHAT AN UNCHECKED NAME BUYS A CALLER is a 900-second write credential for a prefix no manifest
references. The bytes are unreadable — Lance reads the files its manifest names — so this is not a
data-corruption path; it is storage charged to a table for objects nothing will ever read, and a
prefix waiting under a name somebody may create later. Neither is what a credential scoped "to this
branch" is supposed to mean.

CREATING A BRANCH NEEDS NO CREDENTIAL, which is what makes refusing safe. `branches/create` is a
catalog operation against the manifest, not an object-store write, so there is no flow that must vend
for a branch before it exists.

THE SPEC NAMES THE CODE: `lance_docs/ns_catalog/spec.yaml:2434` — "22 - TableBranchNotFound: The
specified table branch does not exist". Raised as the typed error and translated by
`install_problem_handlers`, never a hand-picked status.

A caller holding `can_write_data` on a table is vended for ANY of its branches, a colleague's in-flight one
included: ADR 0159 D3 rules that a table writer writes every branch, pinned with authorization on by
`test_a_table_writer_writes_every_branch_of_its_table.py`. This file pins the
other half: a branch that does not exist is not somebody's work, it is nobody's.
"""

import asyncio
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pytest
from lance_namespace import DescribeTableResponse, TableBranchNotFoundError

from catalog.api.v1.endpoints.credentials import vend_credentials
from catalog.core.config import Settings
from catalog.services.table_claims import DoorTable, ResolvedTable
from lakehouse.database import Database
from lakehouse.lancekit.features import TableFileFormat
from lakehouse.naming import ANONYMOUS
from lakehouse.records.control_root import ControlRoot
from tests import seeding
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged, record_judge
from tests.postgres_server import PostgresDatabase
from tests.vendor_double import RecordingVendor


lance = pytest.importorskip("lance")


class _Namespace:
    """A backend answering `describe_table` with a real on-disk location and nothing else."""

    def __init__(self, location: str) -> None:
        self._location = location

    def describe_table(self, request: Any) -> DescribeTableResponse:  # noqa: ANN401 — the door's own shape
        return DescribeTableResponse(location=self._location)


def _settings() -> Settings:
    # FGA OFF so the write-tier rung check is skipped and the branch lookup is the only thing that can
    # refuse — a 403 from the authz arm would be indistinguishable from the refusal under test.
    # The base judge's two inputs ([[LH-279]]): these tables declare no base outside their own root, so the record
    # is never read and the control root is never reached; and no governed root or bucket to hold a base against
    # ([[LH-209]]).
    return catalog_settings(control_root="/nonexistent/control", root="")


def _door(location: str, database: Database, database_url: str) -> DoorTable:
    """The table the door resolved ``ns$t`` to: its location, whose row records the table's uuid, on a control root beside it."""
    store = ControlRoot(control_root=str(Path(location).parent / "control"))
    if seeding.table_at(database_url, location) is None:
        seeding.put_table(database_url, "0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01", name="ns$t", location=location)
    resolved = ResolvedTable(segments=["ns", "t"], location=location, claim=seeding.table_at(database_url, location))
    return DoorTable(
        cast("Any", _Namespace(location)),
        judged(store, database),
        resolved,
        judge=record_judge(database),
        file_commit=None,
        database=database,
    )


@pytest.fixture
def table(tmp_path: Path) -> str:
    """A real Lance table with one real branch, because the door's question is what the DATASET has."""
    location = str(tmp_path / "t.lance")
    # At 2.1 without stable row ids: the shape the catalog never creates, so a vend answering its own defaults fails.
    lance.write_dataset(pa.table({"id": pa.array([1, 2, 3], pa.int64())}), location, data_storage_version="2.1")
    lance.dataset(location).create_branch("work")
    return location


def _vend(location: str, branch: str, database: Database, database_url: str) -> tuple[Any, RecordingVendor]:
    vendor = RecordingVendor()
    response = asyncio.run(
        vend_credentials(
            id="ns$t",
            # CAST, never an ignore: the door reaches `describe_table` and a handful of settings fields,
            # and standing up a real backend and STS endpoint would add two systems that take no part in
            # this defect. Every attribute the door touches IS present on these.
            table=_door(location, database, database_url),
            settings=cast("Any", _settings()),
            token=None,
            vendor=vendor,
            subject=ANONYMOUS,
            tier="write",
            branch=branch,
        )
    )
    return response, vendor


def test_the_refusal_happens_before_a_credential_is_minted(table: str, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """A door that refused after vending would have already handed out the grant. The vendor records
    every call, so an empty list is the assertion — the raise alone cannot tell the two apart."""
    vendor = RecordingVendor()
    with pytest.raises(TableBranchNotFoundError):
        asyncio.run(
            vend_credentials(
                id="ns$t",
                table=_door(table, catalog_pool, postgres_database.url),
                settings=cast("Any", _settings()),
                token=None,
                vendor=vendor,
                subject=ANONYMOUS,
                tier="write",
                branch="nobody-made-this",
            )
        )

    assert vendor.calls == [], "a credential was minted for a branch that does not exist, then the door raised"


def test_a_vend_for_a_branch_the_table_does_have_is_served(table: str, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """The control, and it is what makes the refusal mean anything: a door that refused every branch
    would satisfy the leg above while breaking the feature the parameter exists for."""
    response, vendor = _vend(table, "work", catalog_pool, postgres_database.url)

    assert len(vendor.calls) == 1, "an existing branch was not vended for"
    # The writer learns the ref's file version and stable-row-id setting from the vend ([[LH-260]]), since a fragment it
    # writes at another version is refused at `version/create`.
    assert (response.mode, response.file_format) == ("direct", TableFileFormat(data_storage_version="2.1", stable_row_ids=False))


@pytest.mark.parametrize("main", [pytest.param("", id="absent"), pytest.param("main", id="named")])
def test_a_vend_for_main_is_untouched(table: str, main: str, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """Main is the ABSENT branch, not a named one, and `branches.list()` has no entry for it — a lookup
    that did not special-case that would refuse every credential the estate vends today. Spelled `main`, it is
    the same ref ([[LH-258]] (b)), so the credential is main's, never one scoped to a `tree/main` prefix."""
    response, vendor = _vend(table, main, catalog_pool, postgres_database.url)

    assert [call["branch"] for call in vendor.calls] == [""], "main's credential was not the one vended"
    assert response.mode == "direct"
