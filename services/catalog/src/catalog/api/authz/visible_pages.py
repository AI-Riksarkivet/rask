"""Pages of a listing, holding only what the caller may see.

A listing judges its own candidates batch by batch, and at most `MOST_JUDGED` of them in one request. One whose candidates
may mostly be hidden first asks OpenFGA for its list of what the caller sees (`seen_by`). A listing of projects, warehouses
or namespaces is decided by that list. A listing of tables is narrowed to it, and each table answered is still checked. A
list that may be cut is not used, and each candidate is then checked.
"""

import asyncio
from bisect import bisect_right
from collections.abc import Awaitable, Callable, Container, Hashable, Sequence
from typing import Final, Literal

from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError

from catalog.api.authz.decisions import Authorization
from catalog.api.authz.rungs import LISTING_BATCH
from catalog.services import table_claims
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit


__all__ = [
    "LISTING_RELATION",
    "MOST_JUDGED",
    "Kept",
    "authorized_names",
    "in_hand",
    "judged_rows",
    "named_record_page",
    "seen_among",
    "seen_by",
]


#: The relation a caller needs on an object to see it listed.
LISTING_RELATION: Final = "can_get_metadata"

#: The most candidates one request judges. It equals the largest page, so a caller who sees everything still gets full pages
#: and one who sees little costs OpenFGA no more than that.
MOST_JUDGED: Final = 1000

#: Whether a listing's own filter keeps an item. It may read the store, so it is asked only about an item the caller may see:
#: a warehouse whose store fails then costs nobody else their listing.
type Kept[T] = Callable[[T], Awaitable[bool]]


async def seen_by(
    authz: Authorization | None, object_type: Literal["project", "warehouse", "namespace", "table"], *, relation: str = LISTING_RELATION
) -> frozenset[str] | None:
    """Every object of a type the caller holds `relation` on.

    `None` tells nothing: authorization is off, or OpenFGA's list may be cut.
    """
    if authz is None:
        return None
    held = await fga_reads.whole_object_list(authz.client, user=authz.subject, relation=relation, object_type=object_type)
    return None if held is None else frozenset(held)


def in_hand[T](candidates: Sequence[tuple[str, T]]) -> Callable[[str | None, int], Awaitable[Sequence[tuple[str, T]]]]:
    """The `fetch` of candidates already read, each a sorted, unique key and its item."""
    keys = [key for key, _ in candidates]

    async def fetch(after: str | None, size: int) -> Sequence[tuple[str, T]]:
        start = 0 if after is None else bisect_right(keys, after)
        return candidates[start : start + size]

    return fetch


async def authorized_names(
    authz: Authorization | None,
    *,
    fetch: Callable[[str | None, int], Awaitable[Sequence[tuple[str, Sequence[str]]]]],
    objects_of: Callable[[Sequence[tuple[str, Sequence[str]]]], Awaitable[Sequence[str | None]]],
    after: str | None,
    limit: int,
    among: Container[str] | None = None,
    kept: Kept[Sequence[str]] | None = None,
) -> tuple[list[str], str | None]:
    """`judged_rows` over names, each with the segments of the object it names, on `LISTING_RELATION`.

    A name with no recorded uuid can hold no grant, so it is left out for every caller. With authorization off every name
    `kept` keeps, asked by its segments, is answered and none is resolved to its uuid.
    """

    async def keyed(cursor: str | None, size: int) -> list[tuple[str, tuple[str, Sequence[str]]]]:
        return [(name, (name, segments)) for name, segments in await fetch(cursor, size)]

    async def resolved(batch: Sequence[tuple[str, Sequence[str]]]) -> Sequence[str | None]:
        return [name for name, _ in batch] if authz is None else await objects_of(batch)

    page, last = await judged_rows(
        authz,
        relation=LISTING_RELATION,
        fetch=keyed,
        objects_of=resolved,
        among=among,
        kept=None if kept is None else lambda named: kept(named[1]),
        after=after,
        limit=limit,
    )
    return [name for name, _ in page], last


async def seen_among(
    authz: Authorization | None,
    relation: str,
    objects: Sequence[str | None],
    *,
    among: Container[str] | None = None,
    lists: fga_reads.SightLists | None = None,
) -> list[bool]:
    """Whether the caller holds `relation` on each of `objects`. Nobody holds it on a `None`.

    `among`, every object the caller holds it on, decides without a question. Otherwise all are asked in one batch, with
    the `lists` of `fga_reads.check_each`.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, which is audited.
    """
    if among is not None:
        return [obj is not None and obj in among for obj in objects]
    present = sorted({obj for obj in objects if obj is not None})
    if authz is None or not present:
        return [obj is not None for obj in objects]
    try:
        allowed = await authz.batch_check(relation, present, lists=lists)
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ_LISTING, AuditOutcome.FAILURE, subject=authz.subject, relation=relation, reason="authz_unavailable")
        raise
    return [obj is not None and allowed.get(obj, False) for obj in objects]


async def judged_rows[K, T](
    authz: Authorization | None,
    *,
    relation: str,
    fetch: Callable[[K | None, int], Awaitable[Sequence[tuple[K, T]]]],
    objects_of: Callable[[Sequence[T]], Awaitable[Sequence[str | None]]],
    among: Container[str] | None = None,
    kept: Kept[T] | None = None,
    after: K | None,
    limit: int,
) -> tuple[list[T], K | None]:
    """The page of candidates the caller holds `relation` on.

    The page fills batch by batch, each twice the one before up to `LISTING_BATCH`, and writes one audit record. It ends at
    `limit` items or at `MOST_JUDGED` candidates, so it may be short, or empty, while more follow.

    Args:
        authz: The caller's authorization; `None`, with authorization off, allows every candidate.
        relation: The relation the caller must hold on each object.
        fetch: Reads up to the number of candidates asked for after a key, in the listing's order.
        objects_of: The object each item of a batch is judged on; `None` leaves the item out.
        among: Every object the caller holds `relation` on (`seen_by`), which then decides. `None` checks each object.
        kept: The listing's own filter on the items the caller may see. `None` keeps them all.
        after: The key to resume after.
        limit: The most items to answer.

    Returns:
        The items, and the key the next page resumes after, `None` once every candidate was judged. The key may be of an
        item the caller may not see: unless it is only a uuid, it leaves the catalog sealed
        (`catalog.api.pagination.ListingTokens`).

    Raises:
        ServiceUnavailableError: OpenFGA did not answer; nothing is listed.
    """
    page: list[T] = []
    lists: fga_reads.SightLists = {}
    cursor, size, judged = after, min(LISTING_BATCH, limit), 0
    while True:
        fetched = await fetch(cursor, size + 1)
        batch, more = fetched[:size], len(fetched) > size
        items = [item for _, item in batch]
        shown = await seen_among(authz, relation, await objects_of(items) if items else [], among=among, lists=lists)
        if kept is not None:
            answers = iter(await asyncio.gather(*(kept(item) for item, seen in zip(items, shown, strict=True) if seen)))
            shown = [seen and next(answers) for seen in shown]
        judged += len(batch)
        for offset, ((key, item), stays) in enumerate(zip(batch, shown, strict=True)):
            if not stays:
                continue
            page.append(item)
            if len(page) == limit:
                _audited(authz, relation=relation, judged=judged, served=len(page))
                return page, key if offset + 1 < len(batch) or more else None
        if not more or judged >= MOST_JUDGED:
            _audited(authz, relation=relation, judged=judged, served=len(page))
            return page, batch[-1][0] if more else None
        cursor, size = batch[-1][0], min(LISTING_BATCH, size * 2, MOST_JUDGED - judged)


def _audited(authz: Authorization | None, *, relation: str, judged: int, served: int) -> None:
    """Audit one page: what it left out is recorded by count, never by name."""
    if authz is not None:
        audit(AuditAction.AUTHZ_LISTING, AuditOutcome.SUCCESS, subject=authz.subject, relation=relation, judged=judged, served=served)


async def named_record_page[K: Hashable, R](
    authz: Authorization | None,
    database: Database,
    *,
    relation: str,
    fetch: Callable[[K | None, int], Awaitable[Sequence[tuple[K, R]]]],
    kept_by: Callable[[R], table_claims.TableRecord],
    after: K | None,
    limit: int,
) -> tuple[list[tuple[str, R]], K | None]:
    """The page of records kept for tables, each with its table's current name, that the caller holds `relation` on.

    A record is judged on its table's uuid. One whose table is gone is listed to nobody.

    Args:
        authz: The caller's authorization; `None`, with authorization off, allows every record.
        database: Where the tables' current names are read.
        relation: The relation asked on each table.
        fetch: Reads up to the number of records asked for after a key, in the listing's order.
        kept_by: The location and uuid a record keeps.
        after: The key to resume after.
        limit: The most records to answer.
    """

    async def named(cursor: K | None, size: int) -> list[tuple[K, tuple[K, R]]]:
        return [(key, (key, record)) for key, record in await fetch(cursor, size)]

    names: dict[K, str] = {}

    async def judged_and_named(batch: Sequence[tuple[K, R]]) -> list[str | None]:
        kept = [kept_by(record) for _, record in batch]
        now = await run_in_threadpool(table_claims.names_now, database, kept)
        names.update((key, name) for (key, _), name in zip(batch, now, strict=True) if name is not None)
        return [fga_ids.table_object(record.uuid) if name is not None else None for record, name in zip(kept, now, strict=True)]

    page, last = await judged_rows(authz, relation=relation, fetch=named, objects_of=judged_and_named, after=after, limit=limit)
    return [(names[key], record) for key, record in page], last
