"""catalog-api-11 — independent per-item I/O on the enumeration and guard paths runs CONCURRENTLY.

Three loops awaited a round trip per item with nothing between them that made the order matter:

* ``list_all_tables`` walks each warehouse's own directory catalog — an estate with N warehouses walked one at a
  time pays N sequential walks on the registry page every browser render;
* ``namespace_subtrees.trash_subtree`` described every descendant table one at a time before filing any trash record;
* ``hierarchy.require_descendants_unprotected`` read one protection record per descendant, sequentially, as the
  PRE-FLIGHT of a cascade — so the guard's cost scaled with the subtree it is protecting.

None of the three is order-sensitive: they are reads whose results are collected before anything is
decided. The DESTRUCTIVE loops next to them (the deregister/trash pair per child, and
``namespace_subtrees.destroy_subtree``'s drops) are deliberately left sequential and are not asserted here — see their
docstrings for why partial, ordered progress is the property they trade concurrency for.

Measured as MAX CONCURRENT IN FLIGHT through the real coroutines: a sequential loop can never exceed
one, so this cannot pass for the wrong reason.
"""

import asyncio
import threading
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi import Request
from lance_namespace import DescribeNamespaceResponse, DescribeTableResponse, LanceNamespace

from catalog.api.authz import hierarchy
from catalog.api.authz.context import AuthzContext
from catalog.api.authz.objects import GovernedObject
from catalog.api.pagination import MAX_LIST_LIMIT
from catalog.api.v1.endpoints import tables as t_ep
from catalog.core import native
from catalog.core.config import Settings
from catalog.services import namespace_subtrees, table_claims
from lakehouse.events.control_events import ControlUuids
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import location_claims, protection, trash
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase


class _Tracker:
    """Counts overlap. ``peak`` is the most calls ever in flight at once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.total = 0

    def enter(self) -> None:
        with self._lock:
            self.live += 1
            self.total += 1
            self.peak = max(self.peak, self.live)

    def leave(self) -> None:
        with self._lock:
            self.live -= 1


def _settings(tmp_path: Path) -> Settings:
    return catalog_settings(root=f"file://{tmp_path}", registry_root=f"file://{tmp_path}")


def _slow(tracker: _Tracker, result: Any = None):
    """A blocking stand-in with a real dwell time, so overlap is observable."""

    def call(*_a: Any, **_kw: Any) -> Any:
        tracker.enter()
        try:
            import time

            time.sleep(0.05)
            return result
        finally:
            tracker.leave()

    return call


# ── the cascade's protection pre-flight ───────────────────────────────────────────────────────────


def test_the_protection_preflight_reads_every_descendant_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _Tracker()
    monkeypatch.setattr(protection, "get_protection", _slow(tracker, None))
    descendants = [GovernedObject(kind="table", segments=["bronze", f"t{i}"], uuid=str(uuid4())) for i in range(8)]

    asyncio.run(hierarchy.require_descendants_unprotected(_settings(tmp_path), descendants, force=False))

    assert tracker.total == 8, f"only {tracker.total} protection records were read for 8 descendants"
    assert tracker.peak > 1, "the cascade's protection pre-flight reads one descendant at a time"


# ── the recoverable cascade's describe pass ───────────────────────────────────────────────────────


def test_the_trash_subtree_describes_every_table_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _Tracker()
    calls: list[str] = []
    settings = _settings(tmp_path)
    descendants = [GovernedObject(kind="table", segments=["bronze", f"t{i}"], uuid=str(uuid4())) for i in range(8)]
    claims = table_claims.claim_store(settings)
    for item in descendants:
        # Each table holds its location's claim under its uuid, as the door that made it left it: the cascade detaches
        # a table only under the claim its name resolves to.
        location_claims.take(
            claims, f"s3://bkt/{item.segments[-1]}.lance", "$".join(item.segments), segments=item.segments, is_gone=lambda _claim: False, uuid=item.uuid
        )

    own_uuid = str(uuid4())
    own = ControlUuids(object_uuid=own_uuid)

    def native_call(_ns: Any, op: str, req: Any) -> Any:
        calls.append(op)
        if op == "describe_table":
            return _slow(tracker, DescribeTableResponse(location=f"s3://bkt/{req.id[-1]}.lance"))()
        # The cascaded namespace, as it stands under the uuid the door identified it by.
        return DescribeNamespaceResponse(properties={UUID_PROPERTY: own_uuid})

    monkeypatch.setattr(native, "call", native_call)
    monkeypatch.setattr(trash, "put", lambda *_a, **_kw: None)

    asyncio.run(
        namespace_subtrees.trash_subtree(
            cast("LanceNamespace", object()), settings, dropped_by=None, segments=["bronze"], descendants=descendants, own=own, grace_days=7
        )
    )

    assert tracker.total == 8, f"only {tracker.total} describes for 8 descendant tables"
    assert tracker.peak > 1, "the recoverable cascade describes its descendants one at a time"
    assert calls.count("deregister_table") == 8, "every descendant must still be detached"


# ── the estate table listing's per-warehouse walks ──────────────────────────────────────────────


def test_the_estate_listing_walks_every_warehouse_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    tracker = _Tracker()
    for i in range(7):
        seeding.put_warehouse(catalog_database.url, {"id": f"wh{i}x", "project": "acme"})

    async def _connection(*_a: Any, **_kw: Any) -> object:
        return object()

    monkeypatch.setattr(t_ep, "namespace_for_warehouse", _connection)
    monkeypatch.setattr(t_ep, "_collect_tables", _slow(tracker, []))

    async def _listed() -> None:
        async with opened_catalog_database() as database:
            await t_ep.list_all_tables(
                context=AuthzContext(client=None, settings=_settings(tmp_path), token=None),
                request=Request({"type": "http", "headers": []}),
                database=database,
                so=StorageOptions(),
                resolver=cast("Any", None),
                limit=MAX_LIST_LIMIT,
            )

    asyncio.run(_listed())

    assert tracker.total == 8, f"only {tracker.total} walks for 8 warehouses"
    assert tracker.peak > 1, "the estate listing walks its warehouses one at a time"
