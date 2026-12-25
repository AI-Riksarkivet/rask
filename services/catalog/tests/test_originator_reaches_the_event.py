"""How a write's event names the person a service made it for.

The author is then the service's own principal, so `rask_lance.originator` is the only field that names the person.
"""

import asyncio
from typing import Any

import pytest

from catalog.core.lineage_emit import BaseLineageEmitter, EmitFields, InputRef, OriginatorBoundEmitter, WarehouseOwner
from catalog.core.provenance_commits import Commit
from catalog.core.run_context import RunContext


class TestTheHeaderIsAClaimAndIsBounded:
    """The header authorizes nothing, so it is not verified, but a notifier addresses a person by it."""

    @pytest.mark.parametrize("raw", ["dex~" + "a" * 200, "user:alice"])
    def test_a_value_that_is_not_a_person_is_dropped(self, raw: str) -> None:
        from catalog.api.dependencies import originator_hint

        assert originator_hint(raw) is None


# An emitter that forgets to pass on one field of `EmitFields` still type-checks, and the event lacks it.


class _RecordingEmitter(BaseLineageEmitter):
    """A real emitter that records what it would send."""

    _job_namespace = "test"
    _dataset_namespace = "lance-namespace://localhost/api/catalog"

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str, commit: Commit | None) -> None:
        self.events.append(event)


def _optional() -> EmitFields:
    """Every optional field set."""
    return EmitFields(
        event_time="2026-10-25T12:00:00+00:00",
        source_uri="s3://bkt/t.lance",
        schema_fields=[],
        inputs=[InputRef(name="acme$src", version=2)],
        run=RunContext(run_id="0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07", job_namespace="pipelines", job="nightly"),
        originator="dex~bob",
        owner=WarehouseOwner(project="tenant"),
    )


async def _create(emitter: Any, optional: EmitFields) -> None:
    await emitter.emit_create(table_id="acme$t", namespace="acme", author="dex~alice", version=4, fields=optional)


def test_every_field_in_the_bundle_reaches_the_emitted_event() -> None:
    emitter = _RecordingEmitter()
    asyncio.run(_create(emitter, _optional()))
    [event] = emitter.events
    facets = event["run"]["facets"]
    assert event["eventTime"] == "2026-10-25T12:00:00+00:00"
    assert (facets["rask_lance"]["originator"], facets["rask_lance"]["project"]) == ("dex~bob", "tenant")
    assert (facets["parent"]["run"], facets["parent"]["job"]) == (
        {"runId": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07"},
        {"namespace": "pipelines", "name": "nightly"},
    )
    assert event["inputs"][0]["name"] == "acme$src"
    assert event["outputs"][0]["facets"]["dataSource"]["uri"] == "s3://bkt/t.lance"


def test_the_originator_binding_still_overrides_only_an_absent_claim() -> None:
    inner = _RecordingEmitter()
    asyncio.run(_create(OriginatorBoundEmitter(inner=inner, originator="dex~carol"), _optional()))
    assert inner.events[-1]["run"]["facets"]["rask_lance"]["originator"] == "dex~bob", "an explicit originator must win"
    absent = _optional().model_copy(update={"originator": None})
    asyncio.run(_create(OriginatorBoundEmitter(inner=inner, originator="dex~carol"), absent))
    assert inner.events[-1]["run"]["facets"]["rask_lance"]["originator"] == "dex~carol", "the bound claim must fill an absent one"
