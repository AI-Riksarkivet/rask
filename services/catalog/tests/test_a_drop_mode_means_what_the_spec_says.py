"""`POST /v1/namespace/{id}/drop` answers a namespace that is not there as `mode` says, wherever the door meets it.

`mode` (`Fail`, the default, or `Skip`) is about a missing namespace; `behavior` is about its contents. The `dir` backend
raises for every mode, so the door has to apply it. `Skip` is what makes a drop safe to retry. Authorization is off here,
because with it on an absent name is refused before the mode is read.
"""

from typing import Any, Literal
from unittest.mock import MagicMock

import pytest
from lance_namespace import DescribeNamespaceResponse, DropNamespaceRequest, DropNamespaceResponse, InvalidInputError, NamespaceNotFoundError
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.idempotency import KeyedDoor
from catalog.api.v1.endpoints import namespaces as ns_ep
from catalog.core.modes import DropMode
from lakehouse.naming import UUID_PROPERTY
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.control_emitter_double import ControlEmitterDouble
from tests.unit.named_resolver import door_resolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


_GHOST_UUID = "5d2f8c1e-4b7a-4e9d-8c3f-0a1b2c3d4e5f"


_SETTINGS = catalog_settings(trash_grace_days=0, control_root="file:///tmp/does-not-matter")

#: Where the door first meets the namespace gone: when it looks its name up, when a cascade lists what it holds, or when
#: the backend drops it. Another request's drop can land between any two of them.
type Gone = Literal["lookup", "listing", "drop"]


async def _drop(
    *,
    mode: str | None,
    gone: Gone | None,
    behavior: str | None,
    monkeypatch: pytest.MonkeyPatch,
    control: ControlEmitterDouble,
) -> DropNamespaceResponse:
    """Call the door with the registry and the backend faked, on a database where no protection is armed."""

    def _collect(_ns: Any, _segments: list[str]) -> list[Any]:
        if gone == "listing":
            raise NamespaceNotFoundError("Namespace not found: ghost")
        return []

    monkeypatch.setattr(ns_ep.namespace_subtrees, "collect_descendants", _collect)

    def _native(_ns: Any, op: str, _req: Any) -> Any:
        if op == "describe_namespace":
            # As the backend answers it: absent, or the namespace with the uuid its create minted.
            if gone == "lookup":
                raise NamespaceNotFoundError("Namespace not found: ghost")
            return DescribeNamespaceResponse(properties={UUID_PROPERTY: _GHOST_UUID})
        if op == "drop_namespace":
            if gone == "drop":
                raise NamespaceNotFoundError("Namespace not found: ghost")
            return DropNamespaceResponse()
        raise AssertionError(f"unexpected native op {op!r}")

    monkeypatch.setattr(ns_ep.native, "call", _native)

    ns, settings = MagicMock(), _SETTINGS
    async with opened_catalog_database() as database:
        return await ns_ep.drop_namespace(
            context=AuthzContext(client=None, settings=settings, token=None),
            database=database,
            id="ghost",
            keyed=KeyedDoor(scope="anonymous", key=None),
            ns=ns,
            resolver=door_resolver(settings),
            announcer=unfiled(control),
            body=DropNamespaceRequest(id=["ghost"], mode=mode, behavior=behavior),
            uuids=NO_OBJECT_UUIDS,
        )


def test_the_drop_vocabulary_is_its_own_closed_set() -> None:
    """An unknown word is refused. Read as `Fail`, a `PURGE` sent here by mistake would drop recoverably and look purged."""
    assert DropMode.parse("Skip") is DropMode.SKIP
    assert DropMode.parse("skip") is DropMode.SKIP
    assert DropMode.parse("SKIP") is DropMode.SKIP
    for absent_or_default in (None, "", "Fail", "fail"):
        assert DropMode.parse(absent_or_default) is DropMode.FAIL, absent_or_default
    for outside in ("nonsense", "Overwrite", "PURGE"):
        with pytest.raises(InvalidInputError):
            DropMode.parse(outside)


@pytest.mark.parametrize(
    ("gone", "behavior"),
    [
        pytest.param("lookup", None, id="absent-when-the-door-looks-it-up"),
        pytest.param("listing", "Cascade", id="gone-when-a-cascade-lists-what-it-holds"),
        pytest.param("drop", None, id="gone-when-the-backend-drops-it"),
    ],
)
@pytest.mark.anyio
async def test_skip_answers_a_namespace_gone_at_any_step_and_announces_nothing(gone: Gone, behavior: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The door reads the namespace more than once before dropping it, and another request can drop it between any two reads."""
    control = ControlEmitterDouble()
    response = await _drop(mode="Skip", gone=gone, behavior=behavior, monkeypatch=monkeypatch, control=control)

    assert isinstance(response, DropNamespaceResponse)
    assert control.events == []


@pytest.mark.parametrize("mode", ["Fail", None])
@pytest.mark.anyio
async def test_the_default_mode_still_reports_the_namespace_is_absent(mode: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NamespaceNotFoundError):
        await _drop(mode=mode, gone="lookup", behavior=None, monkeypatch=monkeypatch, control=ControlEmitterDouble())


@pytest.mark.anyio
async def test_skip_does_not_swallow_a_namespace_that_really_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    control = ControlEmitterDouble()
    await _drop(mode="Skip", gone=None, behavior=None, monkeypatch=monkeypatch, control=control)

    assert [event.action for event in control.events] == ["namespace_dropped"], "a real drop must still be announced"
