"""What the catalog puts in the lineage event of a write."""

import asyncio
import logging
from typing import Any

import pytest

from catalog.core.commit_ids import commit_run_id
from catalog.core.config import Settings
from catalog.core.lineage_emit import (
    CREATE_TABLE,
    INSERT,
    MERGE_INSERT,
    BaseLineageEmitter,
    EmitFields,
    InputPin,
    InputRef,
    build_write_event,
    emit_write_event,
)
from catalog.core.provenance_commits import Commit
from catalog.core.run_context import RunContext
from lakehouse.events.lineage_events import LANCE_FACET, DatasetUuids
from lakehouse.events.openlineage import DEFAULT_DATASET_NAMESPACE
from tests.catalog_settings import DATABASE
from tests.lineage_emitter_double import LineageEmitterDouble
from tests.unit.no_uuids import NO_OBJECT_UUIDS


#: The run a pipeline names with its write. OpenLineage requires a UUID.
_PIPELINE_RUN = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a42"


def _written(event: dict) -> dict:
    """The table the event is about.

    A write of rows is a `RunEvent` with one output. A change without rows is a `DatasetEvent`, which has no run.
    """
    return event["dataset"] if "dataset" in event else event["outputs"][0]


def _facets(event: dict) -> dict:
    """The facets of the table and of the run together.

    `rask_author` and `rask_lance` are on the run of a `RunEvent`, and on the table of a `DatasetEvent`.
    """
    merged = dict(_written(event).get("facets") or {})
    merged.update((event.get("run") or {}).get("facets") or {})
    return merged


def test_build_write_event_stamps_the_project_so_watchers_can_be_found() -> None:
    """People who watch a project are found by `rask_lance.project`. Without it only the author would be told."""
    event = build_write_event(
        table_id="acme-raw$images",
        namespace="acme-raw",
        author="alice",
        version=1,
        operation=CREATE_TABLE,
        run_id="r1",
        event_time="2026-06-24T00:00:00+00:00",
        job_namespace="lance-catalog",
        project="acme",
    )
    assert event["dataset"]["facets"][LANCE_FACET].get("project") == "acme"


def test_build_write_event_omits_an_unsafe_project_rather_than_qualifying_with_it() -> None:
    """A cleaned-up name could be another project's, whose watchers would then be told. So the event names none."""
    event = build_write_event(
        table_id="alpha$raw$images",
        namespace="alpha$raw",
        author="alice",
        version=1,
        operation=CREATE_TABLE,
        run_id="r1",
        event_time="2026-06-24T00:00:00+00:00",
        job_namespace="lance-catalog",
        project="../etc/passwd",
    )
    assert "project" not in event["dataset"]["facets"][LANCE_FACET]


class _Recording(BaseLineageEmitter):
    """The catalog's emitter, which keeps its events in `events` instead of sending them."""

    _job_namespace = "lance-catalog"
    _dataset_namespace = DEFAULT_DATASET_NAMESPACE

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str, commit: Commit | None) -> None:
        self.events.append(event)


def test_emit_write_event_maps_segments_to_canonical_ids_and_awaits_inline() -> None:
    em = LineageEmitterDouble()
    asyncio.run(
        emit_write_event(
            em,
            ["db1", "users"],
            author="alice",
            version=3,
            operation="update",
            uuids=NO_OBJECT_UUIDS,
        )
    )
    # Emitted before the call returns. A background task would be lost with the process.
    assert len(em.writes) == 1
    w = em.writes[0]
    assert w["table_id"] == "db1$users"
    assert w["namespace"] == "db1"
    assert w["operation"] == "update"
    assert w["version"] == 3
    assert w["author"] == "alice"


def test_a_derived_write_event_pins_each_input_at_its_version_and_branch_under_the_writers_run() -> None:
    """A branch numbers its versions apart from main, so an input read from a branch names the branch too.

    The writer's run is the event's `parent`. The event's own run id is the catalog's.
    """
    event = build_write_event(
        table_id="db$served",
        namespace="db",
        author="alice",
        version=7,
        operation=MERGE_INSERT,
        run_id="r1",
        event_time="2026-07-21T00:00:00Z",
        job_namespace="catalog",
        inputs=[InputRef(name="db$cleaned", version=4), InputRef(name="db$review", version=2, branch="draft", branch_identifier="")],
        run=RunContext(run_id=_PIPELINE_RUN, job_namespace="pipelines", job="nightly"),
    )
    parent = {key: value for key, value in event["run"]["facets"]["parent"].items() if not key.startswith("_")}
    assert (parent, {"runId", "job"} & set(event["run"]["facets"]["rask_lance"])) == (
        {"run": {"runId": _PIPELINE_RUN}, "job": {"namespace": "pipelines", "name": "nightly"}},
        set(),
    )
    on_main, on_branch = event["inputs"]
    assert (on_main["facets"]["version"]["datasetVersion"], "rask_lance" in on_main["facets"]) == ("4", False)
    # The empty `branch_identifier` is left out of the event.
    assert (
        on_branch["facets"]["version"]["datasetVersion"],
        on_branch["facets"]["rask_lance"]["ref"],
        "branchIdentifier" in on_branch["facets"]["rask_lance"],
    ) == (
        "2",
        "draft",
        False,
    )


def test_emit_write_event_carries_the_pinned_source_version_through() -> None:
    """Without the version nobody can tell later which rows the write was made from."""
    em = LineageEmitterDouble()
    asyncio.run(
        emit_write_event(
            em,
            ["db1", "dest"],
            author="alice",
            version=9,
            operation=MERGE_INSERT,
            inputs=[InputPin(segments=["db1", "src"], version=5)],
            uuids=NO_OBJECT_UUIDS,
        )
    )
    assert em.writes[0]["inputs"] == [InputRef(name="db1$src", version=5)]


def test_emit_write_event_root_table_has_empty_namespace() -> None:
    em = LineageEmitterDouble()
    asyncio.run(emit_write_event(em, ["t"], author=None, version=None, operation=INSERT, uuids=NO_OBJECT_UUIDS))
    assert em.writes[0]["namespace"] == ""
    assert em.writes[0]["version"] is None


def test_an_emission_the_catalog_is_named_no_bus_for_is_refused_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lineage is switched on and no bus is named. Started like that, the catalog would announce no write and not say so."""
    monkeypatch.setenv("LANCE_LINEAGE_EMIT_ENABLED", "true")
    monkeypatch.delenv("RASK_BUS_URL", raising=False)

    with pytest.raises(ValueError, match="RASK_BUS_URL"):
        Settings.model_validate(dict(DATABASE))


@pytest.mark.parametrize(
    "transaction",
    [
        pytest.param("550e8400-e29b-41d4-a716-446655440000", id="its-transaction-read"),
        # Without the transaction this commit cannot be told from another that had the same version number, so each
        # announcement gets an id of its own.
        pytest.param(None, id="its-transaction-unread"),
    ],
)
def test_a_write_is_announced_with_its_operation_and_version_under_the_commits_run_id(transaction: str | None, caplog: pytest.LogCaptureFixture) -> None:
    emitter = _Recording()

    def announce() -> str:
        uuids = DatasetUuids(table_uuid="0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01")
        fields = EmitFields(uuids=uuids, transaction_uuid=transaction)
        asyncio.run(emitter.emit_write(table_id="a$b", namespace="a", author="alice", version=4, operation=MERGE_INSERT, fields=fields))
        return str(emitter.events[-1]["run"]["runId"])

    with caplog.at_level(logging.WARNING, logger="catalog.core.lineage_emit"):
        first, second = announce(), announce()
    posted = emitter.events[-1]
    assert posted["job"]["name"] == "merge_insert.a$b"
    assert posted["outputs"][0]["facets"]["version"]["datasetVersion"] == "4"
    if transaction is None:
        assert (first != second, caplog.messages.count("run_id_not_derived")) == (True, 2)
        return
    # A commit announced twice is one run. The key is empty because no secret store is configured here.
    assert (
        first
        == second
        == commit_run_id(
            b"",
            table_uuid="0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01",
            branch=None,
            branch_identifier=None,
            version=4,
            transaction_uuid=transaction,
        )
    )


@pytest.mark.asyncio
async def test_a_service_run_can_name_the_person_it_runs_for() -> None:
    """The service signed in, so it is the author. `rask_lance.originator` names the person to tell, and grants nothing."""
    emitter = _Recording()

    await emitter.emit_create(
        table_id="acme-cleaned$annotations", namespace="acme-cleaned", author="service-publisher", version=1, fields=EmitFields(originator="dex~08a8684b-db88")
    )

    [event] = emitter.events
    lance = _facets(event)["rask_lance"]
    assert lance["originator"] == "dex~08a8684b-db88"
    assert _facets(event)["rask_author"]["sub"] == "service-publisher", "the service remains the author; originator is additive"


@pytest.mark.asyncio
async def test_a_non_personal_originator_is_dropped() -> None:
    """An originator is somebody to tell, so it must be one person."""
    emitter = _Recording()

    await emitter.emit_create(table_id="db$t", namespace="db", author="svc", version=1, fields=EmitFields(originator="system"))

    [event] = emitter.events
    assert "originator" not in _facets(event)["rask_lance"]
