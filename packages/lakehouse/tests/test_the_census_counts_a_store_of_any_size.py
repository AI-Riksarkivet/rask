"""The census of the whole store is counted past the page ceiling a one-object read stops at, and ends on a cursor that
does not advance as the outage an unanswered page is ([[LH-635]]).

The census grows with the estate, so it folds each page into its counts and has no page ceiling. What bounds it is the
cursor itself: a continuation token handed out twice, or a server handing out a new one on every page past the caller's
deadline, ends the read rather than answering with part of the store, since the drift report would take every object it
missed for one holding no grant. Driven on a real OpenFGA, the page and the ceiling set small.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from lance_namespace.errors import ServiceUnavailableError

from lakehouse.governed import fga_ids, fga_provision, fga_reads, fga_writes


TABLE = "table:7c1e0d52-1f0b-4d8e-9a57-2b1d5a3e4c10"
READERS = [fga_ids.user_object(f"dex~reader-{n}") for n in range(3)]
#: Three readers of one table, the first of whom reads two more: five tuples, five pages of one.
ELSEWHERE = {(READERS[0], "reader", f"table:7c1e0d52-1f0b-4d8e-9a57-2b1d5a3e4c1{n}") for n in (1, 2)}
GRANTS = {(reader, "reader", TABLE) for reader in READERS} | ELSEWHERE

#: A deadline the cursor that never ends passes well before the stand-in server stops handing out tokens.
DEADLINE_SECONDS = 0.25


def test_the_census_counts_a_store_past_the_read_ceiling_whole(openfga_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    openfga_store.write(*GRANTS)
    monkeypatch.setattr(fga_reads, "READ_PAGE_SIZE", 1)
    monkeypatch.setattr(fga_reads, "READ_MAX_PAGES", 2)

    async def counted() -> fga_reads.GrantCensus:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as client:
            return await fga_reads.census(client, deadline_seconds=30)

    assert asyncio.run(counted()).counts_by_type == {"table": {TABLE.partition(":")[2]: 3} | {obj.partition(":")[2]: 1 for _, _, obj in ELSEWHERE}}


@pytest.mark.parametrize(
    ("cursor", "ends_after", "refusal"),
    [
        pytest.param(lambda _: "the-same-cursor", 2, "handed a continuation token twice after 10 tuples", id="a-cursor-handed-out-twice"),
        pytest.param(lambda n: f"cursor-{n}", 5000, f"had not read its last page after {DEADLINE_SECONDS} s", id="a-new-cursor-on-every-page"),
    ],
)
def test_the_census_ends_on_a_cursor_that_does_not_advance(
    openfga_store: Any, monkeypatch: pytest.MonkeyPatch, cursor: Callable[[int], str], ends_after: int, refusal: str
) -> None:
    openfga_store.write(*GRANTS)
    read_page = fga_reads.read_tuples
    handed: list[str | None] = []

    async def a_cursor_that_does_not_advance(client: Any, *, page_size: int, continuation_token: str | None) -> tuple[list[fga_writes.ClientTuple], str | None]:
        # The server's first page each time, read from it so every page is a real round trip, handed out with the case's
        # cursor until `ends_after` pages and then with none, so a census that does not judge the cursor answers rather
        # than spins.
        handed.append(continuation_token)
        page, _ = await read_page(client, page_size=page_size)
        return page, cursor(len(handed)) if len(handed) <= ends_after else None

    monkeypatch.setattr(fga_reads, "read_tuples", a_cursor_that_does_not_advance)

    async def counted() -> fga_reads.GrantCensus:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as client:
            return await fga_reads.census(client, deadline_seconds=DEADLINE_SECONDS)

    with pytest.raises(ServiceUnavailableError, match=refusal):
        asyncio.run(counted())
