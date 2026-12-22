"""Minutes after a pipeline ran, the estate still answers for it as it did then: its versions, provenance and commit feed.

An estate left running goes on acting on those tables with maintenance passes, event relays and reconnects. The run comes
from an earlier session's `--keep-drive PATH`, and this one takes `--soak PATH` at least `LANCE_E2E_SOAK_SECONDS` later.
"""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import bus
import byo_scenario as scenario
import kept_drive
import pytest
from byo_scenario import Tenant
from correctness import announced, as_named, edges_named, history_of, recorded_edges
from kept_drive import KeptDrive
from tenants import SOAK_SECONDS


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.soak,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


@pytest.fixture(scope="module")
def kept(request: pytest.FixtureRequest) -> Iterator[tuple[Tenant, KeptDrive]]:
    """The kept run and its tenant, signed in again. Both are removed once the tests pass, and stay to be read if one
    fails."""
    path = Path(str(request.config.getoption("--soak")))
    tenant, drive = kept_drive.resume(path)
    soaked = datetime.now(UTC) - drive.kept_at
    wanted = timedelta(seconds=SOAK_SECONDS)
    assert soaked >= wanted, f"the drive kept at {path} has soaked {soaked} of {wanted}: read it after {drive.kept_at + wanted:%Y-%m-%d %H:%M} UTC"
    assert kept_drive.principals(tenant) == drive.principals, "the people signed in now are not the ones who played the drive's parts"
    yield tenant, drive
    if kept_drive.passed_whole(request.session):
        left = tenant.tear_down()
        assert not left, f"the kept tenant {tenant.project} was not fully removed: {left}"
        path.unlink()


def test_the_estate_left_running_still_reads_the_drive_as_the_criteria_did(kept: tuple[Tenant, KeptDrive]) -> None:
    """Every difference is reported at once, since repeating the soak needs a new kept run."""
    tenant, drive = kept
    tables = (drive.run.raw_table, drive.run.cleaned_table)
    history = history_of(tenant.pipeline, tables)
    committed = as_named(drive.run.commits, author=drive.principals["pipeline"])
    owed = edges_named(history)
    edges = recorded_edges(tenant.admin, history, expected=owed)
    feed = announced(tenant.pipeline, drive.run)
    named = {(row.table, row.ref, row.version) for row in feed}
    findings = {
        "versions Lance holds other than as the drive committed them": [
            version for version in sorted(history.keys() | committed.keys(), key=repr) if history.get(version) != committed.get(version)
        ],
        "edges recorded beyond those the versions name": list((Counter(edges) - Counter(owed)).elements()),
        "edges the versions name and the catalog lacks": list((Counter(owed) - Counter(edges)).elements()),
        "versions no feed row names": [version for version in sorted(history, key=repr) if version not in named],
        "feed rows recorded since the drive was kept": [row for row in feed if row not in drive.feed],
        "feed rows gone since the drive was kept": [row for row in drive.feed if row not in feed],
    }

    assert owed and drive.feed, "the kept drive named no input or held no feed row, so there is nothing to soak"
    assert findings == {finding: [] for finding in findings}
