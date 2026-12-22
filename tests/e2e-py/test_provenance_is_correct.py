"""The provenance of one pipeline run is correct: who wrote each version, under which run, from which inputs.

Lance is held to what the pipeline did (`byo_scenario`), and the catalog's provenance door to Lance, whose commits carry the
run and its inputs as `rask.*` transaction properties.
"""

from collections import Counter

import byo_scenario as scenario
import pytest
from byo_scenario import ScenarioRun, Tenant
from correctness import Edge, History, as_named, edges_named, history_of, recorded_edges


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES),
]


@pytest.fixture(scope="module")
def history(byo_tenant: Tenant, byo_run: ScenarioRun) -> History:
    """Every version on main and every branch of the scenario's two tables, and what its commit carries."""
    return history_of(byo_tenant.pipeline, (byo_run.raw_table, byo_run.cleaned_table))


@pytest.fixture(scope="module")
def edges(byo_tenant: Tenant, history: History) -> list[Edge]:
    """The edges the catalog's provenance door answers for those versions."""
    return recorded_edges(byo_tenant.admin, history, expected=edges_named(history))


def test_each_version_is_a_pipeline_commit_carrying_the_run_it_named_and_who_committed_it(history: History, byo_tenant: Tenant, byo_run: ScenarioRun) -> None:
    """Two commits the pipeline makes itself with stock pylance and two through the catalog's create and insert doors,
    which stamp the run from the request's context."""
    assert history == as_named(byo_run.commits, author=byo_tenant.pipeline.principal)


def test_the_catalog_records_one_edge_for_each_input_a_version_names_and_no_other(history: History, edges: list[Edge]) -> None:
    """An edge joins an input at the version read to the version written. One recorded twice fails too."""
    expected = edges_named(history)

    assert expected, "no version names an input, so there is no edge to hold the catalog to"
    assert Counter(edges) == Counter(expected)
