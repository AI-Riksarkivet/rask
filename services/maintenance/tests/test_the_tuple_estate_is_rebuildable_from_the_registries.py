"""Where a project lost its tuples, the rebuild has the catalog tie its warehouses to it again. It grants nobody anything.

A project's record names who created it, and still does after that person was removed as admin.
"""

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx

from lakehouse.records.project_records import ProjectRecord
from maintenance.core.config import MaintenanceSettings
from maintenance.services.rebuild import RebuildReport, plan_rebuild, rebuild_tuples
from maintenance.services.reconcile import ReconcileReport, Sources, UnreferencedProject, UntenantedWarehouse
from tests import seeding


CATALOG = "http://catalog.test"
_DOOR = f"{CATALOG}/management/v1/grants/tenancy/rebuild"


def _settings(**over: object) -> MaintenanceSettings:
    """Built with `model_validate`, so that the names an operator sets are the ones read."""
    base: dict[str, object] = {"MAINTENANCE_TUPLE_REBUILD_ENABLED": True, "MAINTENANCE_TUPLE_REBUILD_DRY_RUN": False, "MAINTENANCE_CATALOG_URL": CATALOG}
    return MaintenanceSettings.model_validate({**base, **over})


def _report(*unreferenced: str) -> ReconcileReport:
    return ReconcileReport(checked_at="2026-09-19T00:00:00Z", unreferenced_projects=[UnreferencedProject(id=p) for p in unreferenced])


def _sources(*, projects: list[dict[str, str]] | None = None, warehouses: list[dict[str, str]] | None = None) -> Sources:
    return Sources(
        project_records=[ProjectRecord.model_validate(record) for record in projects or []],
        warehouse_records=[seeding.warehouse(record) for record in warehouses or []],
    )


_ACME = {"id": "acme", "created_at": "2026-08-07T06:48:27.0329", "created_by": "CiQwOGE4Njg0Yi"}
_ACME_WH = {"id": "acme-bucket", "bucket": "acme-bucket", "root_uri": "s3://acme-bucket", "project": "acme", "status": "active"}


def _link(warehouse: str) -> list[tuple[str, str, str]]:
    """The two tuples that link a warehouse of `acme` to it."""
    return [("project:acme", "project", f"warehouse:{warehouse}"), (f"warehouse:{warehouse}", "child", "project:acme")]


def test_a_stranded_project_is_reported_not_re_granted() -> None:
    """The project needs an admin, but its creator may have been removed as admin on purpose. So a person must decide."""
    planned, unjustified = plan_rebuild(_report("acme"), _sources(projects=[_ACME]))

    assert planned == [], "a project admin grant was written by a repair pass"
    assert [(one.kind, one.id, "decision, not a repair" in one.reason) for one in unjustified] == [("project", "acme", True)]


def test_a_record_with_no_creator_says_so_rather_than_going_quiet() -> None:
    """If the project were skipped, it would look recovered."""
    planned, unjustified = plan_rebuild(_report("orphaned"), _sources(projects=[{"id": "orphaned", "created_at": "2026-08-07T06:48:27Z"}]))

    assert planned == []
    assert [(one.kind, one.id, "no `created_by`" in one.reason) for one in unjustified] == [("project", "orphaned", True)]


def test_under_a_healthy_tenant_only_the_warehouse_that_lost_its_edge_is_planned() -> None:
    report = _report().model_copy(update={"untenanted_warehouses": [UntenantedWarehouse(id="acme-second", project="acme", missing=["child"])]})

    planned, _ = plan_rebuild(report, _sources(projects=[_ACME], warehouses=[_ACME_WH, {"id": "acme-second", "project": "acme"}]))

    assert [record.id for record in planned] == ["acme-second"]


@pytest.fixture
def door(catalog_identity_token: Path) -> Iterator[respx.MockRouter]:
    """The catalog, which writes tuples for maintenance. A request that no route matches fails the test."""
    del catalog_identity_token
    with respx.mock() as router:
        yield router


def _writing(door: respx.MockRouter) -> respx.Route:
    """The door that writes the tuple for each warehouse whose record names a project, and reports the others."""

    def _answer(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)["warehouses"]
        written = [" ".join(edge) for w in asked if w != "acme-second" for edge in _link(w)]
        return httpx.Response(200, json={"written": written, "unjustified": {}})

    return door.post(_DOOR).mock(side_effect=_answer)


async def _run(settings: MaintenanceSettings, warehouses: list[dict[str, str]] | None = None) -> RebuildReport:
    sources = _sources(projects=[_ACME], warehouses=warehouses or [_ACME_WH])
    return await rebuild_tuples(settings, report=_report("acme"), sources=sources)


@pytest.mark.asyncio
async def test_a_disabled_pass_asks_nothing(door: respx.MockRouter) -> None:
    report = await _run(_settings(MAINTENANCE_TUPLE_REBUILD_ENABLED=False))

    assert (report.enabled, report.written) == (False, [])


@pytest.mark.asyncio
async def test_a_dry_run_reports_the_plan_and_asks_nothing(door: respx.MockRouter) -> None:
    report = await _run(_settings(MAINTENANCE_TUPLE_REBUILD_DRY_RUN=True))

    assert [(t.user, t.relation, t.object) for t in report.written] == _link("acme-bucket")


@pytest.mark.asyncio
async def test_the_catalog_writes_the_planned_edges_and_the_pass_reports_what_it_wrote(door: respx.MockRouter) -> None:
    asked = _writing(door)

    report = await _run(_settings())

    assert json.loads(asked.calls.last.request.content) == {"warehouses": ["acme-bucket"]}
    assert [(t.user, t.relation, t.object, t.justified_by) for t in report.written] == [(*edge, "rask.warehouses/acme-bucket") for edge in _link("acme-bucket")]


@pytest.mark.asyncio
async def test_a_door_that_cannot_decide_degrades_rather_than_failing_the_tick(door: respx.MockRouter) -> None:
    """The drift report is still needed when the rebuild could not be made."""
    door.post(_DOOR).mock(return_value=httpx.Response(503, json={"code": 17, "detail": "the store did not answer"}))

    report = await _run(_settings())

    assert (report.written, "could not decide" in (report.error or "")) == ([], True), report.model_dump()


@pytest.mark.asyncio
async def test_the_remainder_beyond_the_cap_is_reported(door: respx.MockRouter) -> None:
    """If OpenFGA lost all its tuples, every project would need the rebuild at once."""
    asked = _writing(door)

    report = await _run(_settings(MAINTENANCE_TUPLE_REBUILD_MAX_PER_TICK=1), warehouses=[_ACME_WH, {"id": "acme-second", "project": "acme"}])

    assert (report.capped, len(json.loads(asked.calls.last.request.content)["warehouses"])) == (1, 1)


@pytest.mark.asyncio
async def test_a_warehouse_whose_record_justifies_no_edge_holds_no_slot_from_one_run_to_the_next(door: respx.MockRouter) -> None:
    asked = _writing(door)
    settings = _settings(MAINTENANCE_TUPLE_REBUILD_MAX_PER_TICK=1)
    sources = _sources(projects=[_ACME], warehouses=[{"id": "acme-second", "project": "acme"}, _ACME_WH])

    for hour in range(8):
        await rebuild_tuples(settings, report=_report("acme").model_copy(update={"checked_at": f"2026-11-26T0{hour}:00:00Z"}), sources=sources)

    assert {warehouse for call in asked.calls for warehouse in json.loads(call.request.content)["warehouses"]} == {"acme-second", "acme-bucket"}
