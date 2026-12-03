"""The catalog's commit feed as a follower reads it (`GET /management/v1/commit-events`, docs/COMMIT-EVENTS.md, ADR 0231).

The one place the live suites read the feed: where a follower starts (the stream's head), a page after a cursor, a
follow until what is wanted has arrived, a read up to the head, and what a row holds. A row is ``{seq, event}``, its
``event`` the CloudEvents envelope the catalog published, the OpenLineage event in its ``data``; a reader keys an event
by the envelope's ``id``, since delivery is at least once.

A cursor is ``int | None``. ``None`` names no place: the next page is the newest messages, as a page with no ``since``
is. A follower never sends ``since=0``, which reads from the oldest message the stream holds, so a head answering 0
(an empty stream, or a newest message whose signers' keys cannot be read yet) is ``None`` here.
"""

import os
import time
from collections.abc import Callable
from typing import Any, Protocol

import requests
from pydantic import BaseModel

from lakehouse.events.lineage_events import AUTHOR_FACET


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
#: The feed's path below the catalog.
FEED = "/management/v1/commit-events"
#: The most stream messages one page reads, the door's own ceiling.
PAGE = 500
#: How long a committed write may take to reach the feed.
SETTLE_SECONDS = float(os.environ.get("LANCE_E2E_SETTLE_SECONDS", "120"))
#: How many times a page refused because the replica's feed seats were taken (429) is asked in all, and the longest
#: wait between two asks whatever its ``Retry-After`` says: a replica serves a few pages at once, by design.
SEATED_ATTEMPTS = 5
LONGEST_WAIT_SECONDS = 5.0

type Cursor = int | None


class Reader(Protocol):
    """A caller of the estate's doors: the session that carries its bearer."""

    @property
    def http(self) -> requests.Session: ...


class Page(BaseModel):
    """One page of the feed: the rows the caller may see, the cursor to pass back, and whether the stream no longer
    holds what followed the cursor sent."""

    events: list[dict[str, Any]]
    cursor: int
    reset: bool


def page(reader: Reader, *, since: Cursor = None, table: str | None = None, limit: int = PAGE) -> Page:
    """One page after ``since`` (the newest ``limit`` messages for ``None``), filtered to ``table`` when one is named; a
    page refused 429 is asked again after its ``Retry-After``, up to ``SEATED_ATTEMPTS`` asks."""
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
    """Where a follower that has read nothing yet starts: the cursor of the newest message the stream holds, or ``None``
    when that is 0, which is no place to follow from."""
    cursor = page(reader, limit=1).cursor
    return cursor if cursor > 0 else None


def lineage_event(row: dict[str, Any]) -> dict[str, Any]:
    """The OpenLineage event a row carries: its envelope's ``data``."""
    return row["event"]["data"]


def lance_facet(row: dict[str, Any]) -> dict[str, Any]:
    """The `rask_lance` facet of a row's event: on the run of a write, on the dataset of a definition change."""
    event = lineage_event(row)
    carrier = event.get("run") or event.get("dataset") or {}
    return (carrier.get("facets") or {}).get("rask_lance") or {}


def author_sub(event: object) -> str | None:
    """The ``sub`` of the verified author an event's `rask_author` facet names, on its run or, for a definition change, on
    its dataset; ``None`` when it names none.

    ``sub`` alone: the facet's ``name`` and the standard ``ownership`` facet are a producer's claim, and a reader holding
    the catalog to whom it verified reads only what the catalog stamped.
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
    """The datasets an OpenLineage event says it wrote: its outputs, or the dataset a definition change changed."""
    outputs = [item for item in event.get("outputs") or [] if isinstance(item, dict)]
    dataset = event.get("dataset")
    return [*outputs, dataset] if isinstance(dataset, dict) else outputs


def _forward(reader: Reader, *, since: Cursor, table: str) -> Page:
    """The page after ``since`` over ``table``, held to the cursor rule: no reset, and a cursor never behind ``since``."""
    read = page(reader, since=since, table=table)
    assert not read.reset, f"the stream no longer holds what followed cursor {since}: a follower lost what it had not read"
    assert since is None or read.cursor >= since, f"the cursor moved backwards: {since} -> {read.cursor}"
    return read


def follow(
    reader: Reader, *, since: Cursor, table: str, until: Callable[[list[dict[str, Any]]], bool], within: float = SETTLE_SECONDS
) -> tuple[list[dict[str, Any]], Cursor]:
    """Follow the feed over ``table`` from ``since`` as the contract says, passing ``cursor`` back as ``since`` every time,
    until the rows read so far satisfy ``until``. The rows, and the cursor to resume from."""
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
    """Every row after ``since`` naming ``table``, read until a page serves nothing and leaves the cursor where it was."""
    rows: list[dict[str, Any]] = []
    cursor = since
    while True:
        read = _forward(reader, since=cursor, table=table)
        rows += read.events
        if not read.events and read.cursor == (cursor or 0):
            return rows
        cursor = read.cursor if read.cursor > 0 else cursor
