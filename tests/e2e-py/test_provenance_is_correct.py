"""Criterion 1, provenance and lineage correct, read off one drive of the shared scenario (XC-091, `byo_scenario`).

Provenance is who wrote each commit, under which run, from which inputs (ADR 0158). Lance holds the ground truth: a
table's version histories, main's and each branch's, and the `rask.*` transaction properties each commit carries
(`read_transaction(v)`; `lance_docs/PROVENANCE.md` § Transaction properties, `catalog.core.run_context`). The catalog
records each commit it announces with the inputs it declared (ADR 0231) and answers it at its provenance door: one edge
for each input a run names, from the version it read to the version and ref it wrote. This module holds Lance to what the
pipeline did, and the provenance door to Lance:

1. every version of every ref of the scenario's tables is a commit the pipeline made, and carries exactly the run it
   named and the person who committed it: raw's stock seed and cleaned's append on `staging` stage their runs through
   `version/create`, and cleaned's create and insert name theirs, with raw at the version they read, in the spec
   Context of the catalog's doors;
2. the provenance door answers exactly one edge for each input a version names, to that version on its ref, on the
   commit's run and by its author, and no other edge for any version of either table.

How each ref's history and the provenance door are read, branches included, is `correctness`'s, which criterion 5's drills
and the soak read the same way.

WHAT IS NOT CLAIMED, and why. That each commit is announced once, by its author, is criterion 4's
(`test_events_are_correct.py`).

Run with `bash scripts/e2e_live.sh -m phase1 --require-live` against the deployed estate, `make e2e-phase1` with the
addresses set, or the e2e-stack lane, which runs it on every push.
"""

from collections import Counter

import bus
import byo_scenario as scenario
import pytest
from byo_scenario import ScenarioRun, Tenant
from correctness import Edge, History, as_named, edges_named, history_of, recorded_edges


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


@pytest.fixture(scope="module")
def history(byo_tenant: Tenant, byo_run: ScenarioRun) -> History:
    """Every version of every ref of the scenario's two tables and what its commit carries, read by the pipeline that
    owns them."""
    return history_of(byo_tenant.pipeline, (byo_run.raw_table, byo_run.cleaned_table))


@pytest.fixture(scope="module")
def edges(byo_tenant: Tenant, history: History) -> list[Edge]:
    """The edges the catalog's provenance door answers for every version of either scenario table, read as the tenant's
    admin."""
    return recorded_edges(byo_tenant.admin, history, expected=edges_named(history))


def test_each_version_is_a_pipeline_commit_carrying_the_run_it_named_and_who_committed_it(history: History, byo_tenant: Tenant, byo_run: ScenarioRun) -> None:
    """The pipeline made every commit and named each one's run. Its stock commits, raw's seed and cleaned's append on
    `staging`, carry the run as the pipeline staged it, which `version/create` admits only under the caller's own
    principal; cleaned's create and insert carry the run the catalog stamped from the spec Context, beside the person
    who called its door."""
    assert history == as_named(byo_run.commits, author=byo_tenant.pipeline.principal)


def test_the_catalog_records_one_edge_for_each_input_a_version_names_and_no_other(history: History, edges: list[Edge]) -> None:
    """Compared as multisets, so an edge recorded twice is not an edge recorded once."""
    expected = edges_named(history)

    assert expected, "no version names an input, so there is no edge to hold the catalog to"
    assert Counter(edges) == Counter(expected)
