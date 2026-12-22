"""Reads whose order does not matter run at once: the describes of a recoverable cascade.

Judged by the most calls in flight at once, which a sequential loop never gets past one.
"""

import asyncio
import threading
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from lance_namespace import DescribeNamespaceResponse, DescribeTableResponse, LanceNamespace
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.authz.objects import GovernedObject
from catalog.core import native
from catalog.core.config import Settings
from catalog.services import namespace_subtrees
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase


class _Tracker:
    """Counts calls. `peak` is the most ever in flight at once."""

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
    """A blocking call that takes long enough for others to overlap it."""

    def call(*_a: Any, **_kw: Any) -> Any:
        tracker.enter()
        try:
            import time

            time.sleep(0.05)
            return result
        finally:
            tracker.leave()

    return call


def test_the_trash_subtree_describes_every_table_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    tracker = _Tracker()
    calls: list[str] = []
    settings = _settings(tmp_path)
    descendants = [GovernedObject(kind="table", segments=["bronze", f"t{i}"], uuid=str(uuid4())) for i in range(8)]
    for item in descendants:
        # The cascade detaches a table only under the row its name resolves to, so each table needs one.
        seeding.put_table(catalog_database.url, item.uuid, name="$".join(item.segments), location=f"s3://bkt/{item.segments[-1]}.lance")

    own_uuid = str(uuid4())

    def native_call(_ns: Any, op: str, req: Any) -> Any:
        calls.append(op)
        if op == "describe_table":
            return _slow(tracker, DescribeTableResponse(location=f"s3://bkt/{req.id[-1]}.lance"))()
        # The namespace being dropped, under the uuid the door identified it by.
        return DescribeNamespaceResponse(properties={UUID_PROPERTY: own_uuid})

    monkeypatch.setattr(native, "call", native_call)
    cascade = namespace_subtrees.Cascade(
        segments=["bronze"],
        root_uuid=own_uuid,
        parent_uuid=None,
        above=[],
        fence=uuid4().hex,
        drop=uuid4().hex,
        dropped_by=None,
        grace_days=7,
        force=False,
    )

    async def _trashed() -> None:
        async def owe(_session: AsyncSession) -> None:
            return None

        async with opened_catalog_database() as database:
            await namespace_subtrees.trash_subtree(
                cast("LanceNamespace", object()), settings, database, cascade=cascade, descendants=descendants, owe=owe, unidentified=[]
            )

    asyncio.run(_trashed())

    assert tracker.total == 8, f"only {tracker.total} describes for 8 descendant tables"
    assert tracker.peak > 1, "the recoverable cascade describes its descendants one at a time"
    assert calls.count("deregister_table") == 8, "every descendant must still be detached"
