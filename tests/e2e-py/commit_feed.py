"""The catalog's commit feed as a follower reads it (`docs/COMMIT-EVENTS.md`).

A row is `{seq, event}`, where `event` is a CloudEvents envelope with the OpenLineage event in its `data`. A cursor of
`None` asks for the newest messages. A follower never sends `since=0`, which reads from the oldest message the stream
holds, so a head of 0 becomes `None` here.
"""

import os
import time
from collections.abc import Callable
from typing import Any, Protocol

import requests
from pydantic import BaseModel

from lakehouse.events.lineage_events import AUTHOR_FACET


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
FEED = "/management/v1/commit-events"
#: The largest page the catalog serves.
PAGE = 500
#: How long a committed write may take to reach the feed.
SETTLE_SECONDS = float(os.environ.get("LANCE_E2E_SETTLE_SECONDS", "120"))
#: A replica serves only a few pages at once and answers 429 beyond that. How often such a page is asked in all, and the
#: longest wait between two asks, whatever `Retry-After` says.
SEATED_ATTEMPTS = 5
LONGEST_WAIT_SECONDS = 5.0

type Cursor = int | None


class Reader(Protocol):
    """A caller of the catalog, whose session carries its bearer."""

    @property
    def http(self) -> requests.Session: ...


class Page(BaseModel):
    """One page of the feed. `reset` says that the stream no longer holds what followed the cursor sent."""

    events: list[dict[str, Any]]
    cursor: int
    reset: bool


def page(reader: Reader, *, since: Cursor = None, table: str | None = None, limit: int = PAGE) -> Page:
    """One page after `since`, or the newest `limit` messages for `None`, asked again when it is refused with a 429."""
    params: dict[str, str | int] = {"limit": limit}
    if since is not None:
        params["since"] = since
    if table is not None:
        params["table"] = table
    for attempt in range(1, SEATED_ATTEMPTS + 1):
        answer = reader.http.get(f"{CATALOG}{FEED}", params=params, timeout=30)
        if answer.status_code != 429 or attempt == SEATED_ATTEMPTS:
            break
        time.sleep(min(float(answer.headers.get("Retry-After") or 1), LONGEST_WAIT_SECONDS))
    assert answer.status_code == 200, f"GET {answer.request.url} -> {answer.status_code}: {answer.text[:500]}"
    return Page.model_validate(answer.json())


def head(reader: Reader) -> Cursor:
    """The cursor of the newest message, where a follower that has read nothing yet starts.

    It is `None` when the stream is empty, or when the keys that signed the newest message cannot be read yet.
    """
    cursor = page(reader, limit=1).cursor
    return cursor if cursor > 0 else None


def lineage_event(row: dict[str, Any]) -> dict[str, Any]:
    """The OpenLineage event a row carries."""
    return row["event"]["data"]


def lance_facet(row: dict[str, Any]) -> dict[str, Any]:
    """The `rask_lance` facet of a row's event. A write carries it on the run, a definition change on the dataset."""
    event = lineage_event(row)
    carrier = event.get("run") or event.get("dataset") or {}
    return (carrier.get("facets") or {}).get("rask_lance") or {}


def author_sub(event: object) -> str | None:
    """The verified author an event names, or `None`.

    It is the `rask_author` facet's `sub`, which the catalog stamps. The facet's `name` and the standard `ownership`
    facet are only what a producer claims.
    """
    if not isinstance(event, dict):
        return None
    for holder in (event.get("run"), event.get("dataset")):
        facets = holder.get("facets") if isinstance(holder, dict) else None
        author = facets.get(AUTHOR_FACET) if isinstance(facets, dict) else None
        sub = author.get("sub") if isinstance(author, dict) else None
        if isinstance(sub, str) and sub.strip():
            return sub
    return None


def written(event: dict[str, Any]) -> list[dict[str, Any]]:
    """The datasets an OpenLineage event says it wrote: its outputs, and the dataset of a definition change."""
    outputs = [item for item in event.get("outputs") or [] if isinstance(item, dict)]
    dataset = event.get("dataset")
    return [*outputs, dataset] if isinstance(dataset, dict) else outputs


def _forward(reader: Reader, *, since: Cursor, table: str) -> Page:
    """The page after `since` over `table`, failing on a reset or on a cursor behind `since`."""
    read = page(reader, since=since, table=table)
    assert not read.reset, f"the stream no longer holds what followed cursor {since}: a follower lost what it had not read"
    assert since is None or read.cursor >= since, f"the cursor moved backwards: {since} -> {read.cursor}"
    return read


def follow(
    reader: Reader, *, since: Cursor, table: str, until: Callable[[list[dict[str, Any]]], bool], within: float = SETTLE_SECONDS
) -> tuple[list[dict[str, Any]], Cursor]:
    """Follow the feed over `table` from `since` until `until` accepts the rows read so far.

    Returns:
        The rows, and the cursor to resume from.
    """
    rows: list[dict[str, Any]] = []
    cursor = since
    deadline = time.monotonic() + within
    while True:
        read = _forward(reader, since=cursor, table=table)
        seen = {row["seq"] for row in rows}
        rows += [row for row in read.events if row["seq"] not in seen]
        cursor = read.cursor if read.cursor > 0 else cursor
        if until(rows):
            return rows, cursor
        assert time.monotonic() < deadline, f"the feed for {table} did not show what was expected within {within:.0f} s: {[lance_facet(r) for r in rows]}"
        time.sleep(2)


def read_forward(reader: Reader, *, since: Cursor, table: str) -> list[dict[str, Any]]:
    """Every row after `since` naming `table`, up to the feed's end."""
    rows: list[dict[str, Any]] = []
    cursor = since
    while True:
        read = _forward(reader, since=cursor, table=table)
        rows += read.events
        if not read.events and read.cursor == (cursor or 0):
            return rows
        cursor = read.cursor if read.cursor > 0 else cursor
