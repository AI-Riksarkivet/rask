"""The repair of drift revokes the grants on objects that no longer exist, which takes access from nobody.

Every other finding names a real record or real bytes, so the repair revokes nothing for it. A table or namespace that
lost the link to its container is linked again.
"""

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from lakehouse.maintenance_doors import MAX_OBJECTS_PER_REQUEST
from maintenance.core.config import MaintenanceSettings
from maintenance.services import repair
from maintenance.services.outcomes import Refused
from maintenance.services.reconcile import (
    GhostObject,
    OrphanBucket,
    OrphanedTrash,
    ReconcileReport,
    UngovernedTable,
    UnlinkedObject,
    UnreachableNamespace,
    UnreferencedProject,
)
from maintenance.services.repair import RepairReport


def _report() -> ReconcileReport:
    """One finding in every category."""
    return ReconcileReport(
        checked_at="2026-09-20T00:00:00Z",
        ghost_projects=[GhostObject(kind="project", id="gone-p", fga_object="project:gone-p", tuples=3)],
        ghost_warehouses=[GhostObject(kind="warehouse", id="gone-w", fga_object="warehouse:gone-w", tuples=2)],
        ghost_tables=[GhostObject(kind="table", id="ns$gone-t", fga_object="table:ns$gone-t", tuples=4)],
        ungoverned_tables=[UngovernedTable(table="ns$live", root="s3://wh")],
        unreachable_namespaces=[UnreachableNamespace(namespace="legacy", root="s3://shared")],
        unreferenced_projects=[UnreferencedProject(id="stranded-p")],
        orphan_buckets=[OrphanBucket(bucket="nobodys-bucket")],
        orphaned_trash=[OrphanedTrash(id="tr-1", uuid="b47e2c9a-5f13-4d86-a2c0-8e6f1b3d5a97", kind="table", location="s3://gone/t.lance")],
    )


CATALOG = "http://catalog.test"
_DOOR = f"{CATALOG}/management/v1/grants/ghosts/revoke"


def _settings(**over: object) -> MaintenanceSettings:
    """Built with `model_validate`, so that the names an operator sets are the ones read."""
    base: dict[str, object] = {"MAINTENANCE_DRIFT_REPAIR_ENABLED": True, "MAINTENANCE_DRIFT_REPAIR_DRY_RUN": True, "MAINTENANCE_CATALOG_URL": CATALOG}
    return MaintenanceSettings.model_validate({**base, **over})


@pytest.fixture
def door(catalog_identity_token: Path) -> Iterator[respx.MockRouter]:
    """The catalog, which revokes for maintenance. A request that no route matches fails the test."""
    del catalog_identity_token
    with respx.mock() as router:
        yield router


def _revoking(door: respx.MockRouter, *, kept: str | None = None) -> respx.Route:
    """The door that revokes, for every object it is asked about except `kept`, which the catalog still knows."""

    def _answer(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)["objects"]
        revoked = {obj: 2 for obj in asked if obj != kept}
        return httpx.Response(200, json={"revoked": revoked, "refused": {kept: "a trash record keeps the table for its undrop"} if kept else {}})

    return door.post(_DOOR).mock(side_effect=_answer)


async def _repair(settings: MaintenanceSettings) -> RepairReport:
    return await repair.repair_drift(settings, report=_report())


@pytest.mark.asyncio
async def test_a_dry_run_plans_and_asks_nothing(door: respx.MockRouter) -> None:
    """An operator reads the plan before turning the repair on. No route is set here, so any request fails the test."""
    raw, other, bare, strayed = "namespace:raw", "namespace:other", "table:bare", "table:strayed"
    report = _report()
    report.ungoverned_tables += [UngovernedTable(table="wh$raw$bare", root="s3://wh", fga_object=bare, container=raw, missing=["parent", "child"])]
    report.unlinked_objects = [
        UnlinkedObject(
            kind="table", id="strayed", fga_object=strayed, name="wh$raw$strayed", container=raw, missing=["parent", "child"], linked_elsewhere=[other]
        )
    ]

    # Room for the three ghosts and one link: the table linked elsewhere, which the catalog always refuses, takes none.
    out = await repair.repair_drift(_settings(MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK=4), report=report)

    assert (out.dry_run, len(out.revoked), out.capped) == (True, 3, 0), out.model_dump()
    assert [(link.fga_object, link.written) for link in out.linked] == [(bare, [f"{raw} parent {bare}", f"{bare} child {raw}"])]
    assert sorted(out.refused) == ["orphan_buckets", "orphaned_trash", "unreachable_namespaces", "unreferenced_projects"]


@pytest.mark.asyncio
async def test_disabled_does_not_even_plan(door: respx.MockRouter) -> None:
    out = await _repair(_settings(MAINTENANCE_DRIFT_REPAIR_ENABLED=False))

    assert (out.enabled, out.revoked) == (False, [])


@pytest.mark.asyncio
async def test_armed_asks_the_catalog_for_exactly_the_planned_objects_and_reports_what_it_kept(door: respx.MockRouter) -> None:
    asked = _revoking(door, kept="table:ns$gone-t")

    out = await _repair(_settings(MAINTENANCE_DRIFT_REPAIR_DRY_RUN=False))

    assert sorted(json.loads(asked.calls.last.request.content)["objects"]) == ["project:gone-p", "table:ns$gone-t", "warehouse:gone-w"]
    assert sorted((r.fga_object, r.tuples) for r in out.revoked) == [("project:gone-p", 2), ("warehouse:gone-w", 2)]
    assert out.kept_by_the_catalog == [Refused(kind="table", id="ns$gone-t", reason="a trash record keeps the table for its undrop")]


@pytest.mark.asyncio
async def test_a_door_that_cannot_decide_degrades_rather_than_failing_the_tick(door: respx.MockRouter) -> None:
    """The drift report is still needed when the repair could not be made."""
    door.post(_DOOR).mock(return_value=httpx.Response(503, json={"code": 17, "detail": "the store did not answer"}))

    out = await _repair(_settings(MAINTENANCE_DRIFT_REPAIR_DRY_RUN=False))

    assert (out.revoked, "could not decide" in (out.error or "")) == ([], True), out.model_dump()


@pytest.mark.asyncio
async def test_the_cap_truncates_and_says_it_did(door: respx.MockRouter) -> None:
    """If the run did not say so, what it left would look repaired."""
    asked = _revoking(door)

    out = await _repair(_settings(MAINTENANCE_DRIFT_REPAIR_DRY_RUN=False, MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK=2))

    assert (len(out.revoked), out.capped, len(json.loads(asked.calls.last.request.content)["objects"])) == (2, 1, 2)


@pytest.mark.asyncio
async def test_a_ghost_the_catalog_keeps_holds_no_slot_from_one_run_to_the_next(door: respx.MockRouter) -> None:
    asked = _revoking(door, kept="project:gone-p")
    settings = _settings(MAINTENANCE_DRIFT_REPAIR_DRY_RUN=False, MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK=1)

    for hour in range(8):
        await repair.repair_drift(settings, report=_report().model_copy(update={"checked_at": f"2026-11-26T0{hour}:00:00Z"}))

    assert {obj for call in asked.calls for obj in json.loads(call.request.content)["objects"]} == {"project:gone-p", "warehouse:gone-w", "table:ns$gone-t"}


@pytest.mark.asyncio
async def test_a_pass_at_the_largest_cap_sends_one_request_the_door_takes(door: respx.MockRouter) -> None:
    asked = _revoking(door)
    ghosts = [GhostObject(kind="project", id=f"gone-{n}", fga_object=f"project:gone-{n}", tuples=1) for n in range(MAX_OBJECTS_PER_REQUEST + 1)]
    report = ReconcileReport(checked_at="2026-11-26T00:00:00Z", ghost_projects=ghosts)
    settings = _settings(MAINTENANCE_DRIFT_REPAIR_DRY_RUN=False, MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK=MAX_OBJECTS_PER_REQUEST)

    out = await repair.repair_drift(settings, report=report)

    assert (len(out.revoked), out.capped, out.error, asked.call_count) == (MAX_OBJECTS_PER_REQUEST, 1, None, 1)


@pytest.mark.parametrize("cap", ["MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK", "MAINTENANCE_TUPLE_REBUILD_MAX_PER_TICK"])
def test_a_cap_above_what_one_request_names_is_refused_at_boot(cap: str) -> None:
    """A run sends one request, and the door refuses a list that is too long as a whole, so nothing would be repaired."""
    with pytest.raises(ValidationError, match=f"less than or equal to {MAX_OBJECTS_PER_REQUEST}"):
        _settings(**{cap: MAX_OBJECTS_PER_REQUEST + 1})


def test_every_drift_category_is_either_handled_or_refused_by_name() -> None:
    """Whoever adds a category must decide which it is. In neither list, it would be skipped and nobody told."""
    from maintenance.services.reconcile import CATEGORIES

    handled, refused = {*repair._REVOCABLE, *repair._RELINKED}, set(repair._REFUSED)
    unclassified = sorted(set(CATEGORIES) - (handled | refused))

    assert unclassified == [], f"{unclassified} are drift categories this pass neither handles nor refuses by name — classify them in `repair.py`"
    assert not (handled & refused), "a category cannot be both handled and refused"
