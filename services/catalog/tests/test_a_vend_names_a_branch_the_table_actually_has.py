"""A write credential is vended only for a branch the table has.

An unchecked name would give write access to a prefix no manifest names: storage charged to the table that nothing reads,
waiting under a name somebody may create later. A branch name may hold `/`, so its shape cannot settle this.
"""

import asyncio
from pathlib import Path
from typing import Any, cast

import lance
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


class _Namespace:
    """A backend answering `describe_table` with a real on-disk location and nothing else."""

    def __init__(self, location: str) -> None:
        self._location = location

    def describe_table(self, request: Any) -> DescribeTableResponse:  # noqa: ANN401 — the door's own shape
        return DescribeTableResponse(location=self._location)


def _settings() -> Settings:
    # With FGA off the branch lookup is the only thing that can refuse.
    # What the base check reads. These tables declare no base outside their own root, so neither is reached.
    return catalog_settings(control_root="/nonexistent/control", root="")


def _door(location: str, database: Database, database_url: str) -> DoorTable:
    """The table the door resolved `ns$t` to, at `location`."""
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
        originator=None,
    )


@pytest.fixture
def table(tmp_path: Path) -> str:
    """A real Lance table with one branch."""
    location = str(tmp_path / "t.lance")
    # At 2.1 without stable row ids, which the catalog never creates, so a vend that answers its own defaults fails.
    lance.write_dataset(pa.table({"id": pa.array([1, 2, 3], pa.int64())}), location, data_storage_version="2.1")
    lance.dataset(location).create_branch("work")
    return location


def _vend(location: str, branch: str, database: Database, database_url: str) -> tuple[Any, RecordingVendor]:
    vendor = RecordingVendor()
    response = asyncio.run(
        vend_credentials(
            id="ns$t",
            # The doubles carry every attribute the door reads.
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
    """A door that refused after vending would raise the same error, so the vendor's recorded calls are what is checked."""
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
    """The credential comes with the branch's own file format, which the writer has to follow."""
    response, vendor = _vend(table, "work", catalog_pool, postgres_database.url)

    assert len(vendor.calls) == 1, "an existing branch was not vended for"
    # The writer learns the file version from the vend, since a fragment at another one is refused when it commits.
    assert (response.mode, response.file_format) == ("direct", TableFileFormat(data_storage_version="2.1", stable_row_ids=False))


@pytest.mark.parametrize("main", [pytest.param("", id="absent"), pytest.param("main", id="named")])
def test_a_vend_for_main_is_untouched(table: str, main: str, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """`branches.list()` has no entry for main, so the lookup must let it through, unnamed or spelled `main`. Neither may be
    scoped to a `tree/main` prefix."""
    response, vendor = _vend(table, main, catalog_pool, postgres_database.url)

    assert [call["branch"] for call in vendor.calls] == [""], "main's credential was not the one vended"
    assert response.mode == "direct"
