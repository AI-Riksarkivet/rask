"""The batch authorizer asks OpenFGA once per relation, however many operations the client's body names.

One check per operation would be one sequential round trip each, before any work is authorized.
"""

import asyncio
import uuid
from typing import Any, cast, override

import pytest
from fastapi import Request
from openfga_sdk.client import OpenFgaClient

from catalog.api.authz import route_guard, rungs
from catalog.api.dependencies import Resolver
from lakehouse.governed import fga_reads


_CLIENT = cast("OpenFgaClient", object())


class _EveryTableHolds(Resolver):
    """Resolves every table name to a uuid derived from the name, reading no store."""

    def __init__(self) -> None:
        pass

    @override
    async def object(self, kind: str, segments: list[str]) -> str | None:
        return f"{kind}:{uuid.uuid5(uuid.NAMESPACE_URL, '$'.join(segments))}"


class _FakeRequest:
    """All `authorize_batch` reads of a request is `await request.json()`."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    async def json(self) -> dict[str, Any]:
        return self._body


def _owner_body(n: int) -> dict[str, Any]:
    op = next(iter(rungs.BATCH_OWNER_OPS))
    return {"operations": [{op: {"id": ["db1", f"t{i}"]}} for i in range(n)]}


def _drive(body: dict[str, Any]) -> list[tuple[str, int]]:
    """Run the real authorizer and return each batch as `(relation, size)`.

    Only `batch_check` is recorded: a single check would reach the bare-object client and fail the run.
    """
    batches: list[tuple[str, int]] = []

    async def rec_batch(_client: object, *, user: str, relation: str, objects: list[str]) -> dict[str, bool]:
        batches.append((relation, len(objects)))
        return dict.fromkeys(objects, True)

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(fga_reads, "batch_check", rec_batch)
        asyncio.run(route_guard.authorize_batch(cast("Request", _FakeRequest(body)), _CLIENT, _EveryTableHolds(), user="dex~alice"))
    finally:
        monkey.undo()
    return batches


def test_twenty_owner_tier_ops_cost_one_round_trip_not_twenty() -> None:
    batches = _drive(_owner_body(20))
    assert batches == [("can_deregister", 20)]


@pytest.mark.parametrize("owned", [pytest.param((), id="neither-owned"), pytest.param(("t0",), id="one-owned"), pytest.param(("t0", "t1"), id="both-owned")])
def test_a_denied_owner_object_is_still_refused_by_name(openfga_store: Any, owned: tuple[str, ...]) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """The refusal names each table alice does not own by the name the body gave, never by the uuid its grants are held by."""
    from lance_namespace import PermissionDeniedError

    from lakehouse.governed import fga_provision

    if owned:
        openfga_store.write(*(("user:dex~alice", "owner", f"table:{uuid.uuid5(uuid.NAMESPACE_URL, f'db1${name}')}") for name in owned))

    async def _authorized() -> None:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as client:
            await route_guard.authorize_batch(cast("Request", _FakeRequest(_owner_body(2))), client, _EveryTableHolds(), user="dex~alice")

    refused = {f"db1${name}" for name in ("t0", "t1") if name not in owned}
    if not refused:
        asyncio.run(_authorized())
        return
    with pytest.raises(PermissionDeniedError) as denied:
        asyncio.run(_authorized())
    assert {name for name in ("db1$t0", "db1$t1") if name in str(denied.value)} == refused, str(denied.value)
