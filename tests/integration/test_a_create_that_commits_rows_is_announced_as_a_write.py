"""A create that commits rows is announced on the commit feed as a write, and one that commits none as a dataset change.

Only a run event carries the version a write made, so a follower would miss the first version's rows if a create that
wrote them were announced as a dataset change.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import lance
import lance_namespace
import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.callers import person
from tests.integration.live_catalog import catalog_bus, live_catalog


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_NAMESPACE = "lance_catalog$acme-cleaned"
_TABLE = f"{_NAMESPACE}$pages"


def _rows(count: int) -> pa.Table:
    return pa.table({"id": pa.array(range(count), pa.int64())})


def _through_the_create_door(catalog_url: str, rows: pa.Table) -> None:
    created = httpx.post(f"{catalog_url}/v1/table/{_TABLE}/create", content=encode_arrow_stream(rows), headers=_ARROW, timeout=60)
    assert created.status_code == 200, created.text


def _through_a_stock_client(catalog_url: str, rows: pa.Table) -> None:
    stock = lance_namespace.connect("rest", {"uri": catalog_url})
    lance.write_dataset(
        rows, namespace_client=stock, table_id=[*_NAMESPACE.split("$"), "pages"], mode="create", data_storage_version="2.2", enable_stable_row_ids=True
    )


DOORS: dict[str, Callable[[str, pa.Table], None]] = {"create": _through_the_create_door, "version/create": _through_a_stock_client}


@contextmanager
def _signed_in(name: str) -> Generator[None]:
    """Authenticate every request to the catalog as `name`, without a token."""
    from catalog.api.security import authenticate
    from catalog.main import app

    caller = person(name)
    app.dependency_overrides[authenticate] = lambda: caller
    try:
        yield
    finally:
        app.dependency_overrides.pop(authenticate, None)


def _feed(catalog_url: str) -> list[dict[str, Any]]:
    """Every OpenLineage event on the commit feed, oldest first."""
    seen: list[dict[str, Any]] = []
    cursor = 0
    with httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        while True:
            page = catalog.get("/management/v1/commit-events", params={"since": cursor, "limit": 500}).json()
            seen += [row["event"]["data"] for row in page["events"]]
            if not page["events"]:
                return seen
            cursor = page["cursor"]


def _facets(event: dict[str, Any]) -> dict[str, Any]:
    """The facets holding `rask_lance` and `rask_author`: the run's, or the dataset's in a dataset change."""
    return event["run"]["facets"] if "run" in event else event["dataset"]["facets"]


@pytest.mark.parametrize("door", list(DOORS))
@pytest.mark.parametrize("count", [2, 0], ids=["rows", "no-rows"])
def test_a_create_that_commits_rows_is_announced_as_a_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, door: str, count: int) -> None:
    catalog_bus(monkeypatch)
    with live_catalog(tmp_path / "catalog", monkeypatch) as catalog_url, _signed_in("alice"):
        assert httpx.post(f"{catalog_url}/v1/namespace/{_NAMESPACE}/create", json={}, timeout=60).status_code == 200
        DOORS[door](catalog_url, _rows(count))
        creates = [event for event in _feed(catalog_url) if _facets(event)["rask_lance"]["operation"] == "create_table"]

    assert len(creates) == 1, f"{door}: the create must appear once in the feed, got {creates}"
    (event,) = creates
    assert _facets(event)["rask_author"]["sub"] == "dex~alice", f"{door}: the create is not the verified caller's: {_facets(event)}"
    if count == 0:
        assert "job" not in event and "run" not in event, f"{door}: a create that committed no rows ran no job: {event}"
        return
    assert "job" in event and "run" in event, f"{door}: a create that committed rows was announced as a dataset change: {event}"
    assert event["eventType"] == "COMPLETE"
    (output,) = event["outputs"]
    assert output["name"] == _TABLE
    assert output["facets"]["version"]["datasetVersion"] == "1", f"{door}: the write does not name the version it made: {output['facets']}"
    assert output["facets"]["lifecycleStateChange"]["lifecycleStateChange"] == "CREATE", output["facets"]
