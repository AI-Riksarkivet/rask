"""`POST /v1/namespace/{id}/drop` accepted `mode` and answered not-found whatever it said.

`DropNamespaceRequest` carries TWO orthogonal fields and the door read only one. `behavior`
(Cascade/Restrict — what to do about the CONTENTS) is honoured via `DropBehavior.parse`. `mode`
(Fail/Skip — what to do when the namespace to drop IS NOT THERE) was never read.

Its contract, from the generated model rather than a paraphrase: "Fail (default): the server must
return 400 indicating the namespace to drop does not exist. Skip: the server must return 204 indicating
the drop operation has succeeded."

MEASURED 2026-09-13 against a real `dir` namespace: `drop_namespace` raises `NamespaceNotFoundError`
for EVERY mode — default, `Skip`, `skip` and `Fail` alike. So the backend supplies nothing here and the
door has to, exactly as it does for `ExistOk` on the create twin.

`Skip` IS THE IDEMPOTENCY LEVER, which is why this is not a status-code nicety. It is how a client
makes a drop safe to retry: run it again and a namespace already gone counts as success. Ignoring it
means the second attempt errors, which is precisely what breaks a caller recovering from a partial
failure — the same shape that made `undrop_namespace` non-resumable, arriving on the drop side.

IT IS NOT A `CreateMode`. Fail/Skip is its own closed set beside `DropBehavior`, defaulting to `FAIL`
— the spec's default, and the direction that errors rather than silently claiming a drop succeeded. A
value outside it is refused as InvalidInput naming it, before the door reads anything (owner ruling
2026-09-25): folded to `Fail`, a `{"mode": "PURGE"}` meant as the `purge` query parameter drops
recoverably and is reported as the purge it was not.

A SKIPPED DROP ANNOUNCES NOTHING. Nothing was dropped, so emitting `namespace_dropped` would tell every
subscriber of the control stream that an object died when none did. What a Skip over an absent namespace
cleans up is pinned on the real app in `tests/integration/test_a_namespace_mode_does_what_the_spec_says.py`.
"""

from typing import Any
from unittest.mock import MagicMock

import pytest
from lance_namespace import DescribeNamespaceResponse, DropNamespaceRequest, DropNamespaceResponse, InvalidInputError, NamespaceNotFoundError
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.idempotency import KeyedDoor
from catalog.api.v1.endpoints import namespaces as ns_ep
from catalog.core.modes import DropMode
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.naming import UUID_PROPERTY
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.unit.named_resolver import door_resolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


_GHOST_UUID = "5d2f8c1e-4b7a-4e9d-8c3f-0a1b2c3d4e5f"


_SETTINGS = catalog_settings(trash_grace_days=0, control_root="file:///tmp/does-not-matter")


async def _drop(
    *,
    mode: str | None,
    exists: bool,
    behavior: str | None,
    monkeypatch: pytest.MonkeyPatch,
    announced: list[str],
    reads: list[str] | None = None,
) -> DropNamespaceResponse:
    """Drive the door with the protection read, the registry and the backend all faked.

    The protection read finds no record, so the guards pass, each answering a different question with its own
    suite; what is under test is what the door does with `mode` once they pass.
    """
    reads = [] if reads is None else reads

    def _protection(*_a: Any, **_k: Any) -> None:
        reads.append("protection")

    monkeypatch.setattr(ns_ep.protection, "get_protection", _protection)
    monkeypatch.setattr(ns_ep.protection, "clear_protection", lambda *a, **k: None)

    class _Announced:
        async def emit(self, event: CatalogControlEvent) -> None:
            announced.append(event.action)

    def _collect(_ns: Any, _segments: list[str]) -> list[Any]:
        if not exists:
            raise NamespaceNotFoundError("Namespace not found: ghost")
        return []

    monkeypatch.setattr(ns_ep.namespace_subtrees, "collect_descendants", _collect)

    def _native(_ns: Any, op: str, _req: Any) -> Any:
        if op == "describe_namespace":
            # As the backend answers it: absent, or the namespace with the uuid its create minted (ADR 0173 §2).
            if not exists:
                raise NamespaceNotFoundError("Namespace not found: ghost")
            return DescribeNamespaceResponse(properties={UUID_PROPERTY: _GHOST_UUID})
        if op == "drop_namespace":
            if not exists:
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
            keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
            ns=ns,
            resolver=door_resolver(settings),
            announcer=unfiled(_Announced()),
            body=DropNamespaceRequest(id=["ghost"], mode=mode, behavior=behavior),
            uuids=NO_OBJECT_UUIDS,
        )


def test_the_drop_vocabulary_is_its_own_closed_set() -> None:
    """Fail/Skip, and only Fail/Skip: a create word is outside it and is refused, not read as the default."""
    assert DropMode.parse("Skip") is DropMode.SKIP
    assert DropMode.parse("skip") is DropMode.SKIP
    assert DropMode.parse("SKIP") is DropMode.SKIP
    for absent_or_default in (None, "", "Fail", "fail"):
        assert DropMode.parse(absent_or_default) is DropMode.FAIL, absent_or_default
    for outside in ("nonsense", "Overwrite", "PURGE"):
        with pytest.raises(InvalidInputError):
            DropMode.parse(outside)


@pytest.mark.anyio
async def test_skip_also_covers_the_cascade_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cascade drop touches existence EARLIER — it enumerates descendants first — so a `Skip` that
    only guarded the plain drop would still raise for exactly the caller most likely to be retrying."""
    announced: list[str] = []
    response = await _drop(mode="Skip", exists=False, behavior="Cascade", monkeypatch=monkeypatch, announced=announced)

    assert isinstance(response, DropNamespaceResponse)
    assert announced == []


@pytest.mark.parametrize("mode", [None, "Fail"])
@pytest.mark.anyio
async def test_the_default_mode_still_reports_the_namespace_is_absent(mode: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """`Fail` is the default, spelled or omitted."""
    with pytest.raises(NamespaceNotFoundError):
        await _drop(mode=mode, exists=False, behavior=None, monkeypatch=monkeypatch, announced=[])


@pytest.mark.anyio
async def test_skip_does_not_swallow_a_namespace_that_really_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Skip` changes the ABSENT case only. A namespace that exists is still dropped, and that drop is
    still announced — otherwise the flag would quietly turn every drop into a no-op."""
    announced: list[str] = []
    await _drop(mode="Skip", exists=True, behavior=None, monkeypatch=monkeypatch, announced=announced)

    assert announced == ["namespace_dropped"], f"a real drop must still be announced, got {announced}"
