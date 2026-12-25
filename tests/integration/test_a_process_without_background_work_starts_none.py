"""The rows pods run no timer, backfill or control lane and make no estate warehouse: the catalog's other pods do, once."""

import asyncio
from pathlib import Path
from typing import override

import pytest
from lance_namespace import NamespaceExistsRequest, NamespaceNotFoundError, connect

from lakehouse.process.supervision import Supervisor, Work
from tests.integration.live_catalog import catalog_bus, live_catalog


def test_a_process_with_background_work_off_starts_only_what_its_doors_need(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: set[str] = set()

    class Recorded(Supervisor):
        @override
        def keep(self, name: str, loop: Work) -> asyncio.Task[None]:
            started.add(name)
            return super().keep(name, loop)

        @override
        def start(self, name: str, work: Work) -> asyncio.Task[None]:
            started.add(name)
            return super().start(name, work)

    catalog_bus(monkeypatch)
    monkeypatch.setattr("catalog.main.Supervisor", Recorded)
    monkeypatch.setenv("LANCE_COMMIT_RECONCILE_PERIOD_SECONDS", "3600")
    monkeypatch.setenv("LANCE_CONTROL_EMIT_ENABLED", "true")

    def started_with(background_work: str) -> tuple[set[str], bool]:
        started.clear()
        root = tmp_path / background_work
        root.mkdir()
        with live_catalog(root, monkeypatch, LANCE_BACKGROUND_WORK=background_work):
            pass
        try:
            connect("dir", {"root": str(root)}).namespace_exists(NamespaceExistsRequest(id=["lance_catalog"]))
        except NamespaceNotFoundError:
            return set(started), False
        return set(started), True

    everything, made_the_estate = started_with("true")
    needed, made_it_again = started_with("false")

    assert (made_the_estate, made_it_again) == (True, False)
    assert everything - needed == {"warehouse-grant-backfill", "estate-warehouse", "catalog-control-lane", "timer-catalog-commit-reconcile"}
    assert not {name for name in needed if name.startswith("timer-")}
    assert needed, "the health watch and the credentials' renewals still run"
