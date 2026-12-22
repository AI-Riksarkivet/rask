"""When OpenFGA is missing, down or answers only in part, the catalog refuses with 503 and never lets anybody in.

OpenFGA is stubbed, because a real one does not fail on demand.
"""

from collections.abc import Callable
from typing import cast, override
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from lance_namespace import (
    DescribeNamespaceRequest,
    DescribeNamespaceResponse,
    DescribeTableResponse,
    LanceNamespace,
    ServiceUnavailableError,
)
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientTuple
from openfga_sdk.client.models.batch_check_response import ClientBatchCheckResponse
from openfga_sdk.client.models.batch_check_single_response import ClientBatchCheckSingleResponse
from openfga_sdk.models.check_error import CheckError
from starlette.concurrency import run_in_threadpool

from catalog.api.dependencies import get_namespace, get_resolver, request_settings, warehouse_object
from catalog.services import object_uuids, table_claims
from catalog.services.table_claims import ResolvedTable
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.naming import UUID_PROPERTY
from tests.app_state import app_of
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.unit.named_resolver import NamedResolver, uuid_of


def _table(name: str) -> str:
    """The OpenFGA object of the table `name` when no row holds its location."""
    return f"table:{uuid_of('table', name.split('$'))}"


def _described_namespace(request: DescribeNamespaceRequest | dict[str, list[str]]) -> DescribeNamespaceResponse:
    """What the backend double answers for a namespace, with the uuid `_namespace` gives it."""
    segments = request["id"] if isinstance(request, dict) else list(request.id or [])
    return DescribeNamespaceResponse(properties={UUID_PROPERTY: uuid_of("namespace", segments)})


class _DoubleResolver(NamedResolver):
    """Resolves names through the backend double.

    A table with no row still resolves, to the object `_table` names, so a test need not write one. A name of one segment
    is a warehouse.
    """

    def __init__(self, ns: LanceNamespace, database: Database) -> None:
        super().__init__()
        self._ns = ns
        self._database = database

    @override
    async def table(self, segments: list[str], *, ns: LanceNamespace | None = None) -> ResolvedTable:
        return await run_in_threadpool(table_claims.resolve, self._ns, self._database, list(segments))

    @override
    async def namespace_properties(self, segments: list[str], *, ns: LanceNamespace | None = None) -> dict[str, str] | None:
        return await run_in_threadpool(object_uuids.namespace_properties, self._ns, list(segments))

    @override
    async def object(self, kind: str, segments: list[str]) -> str | None:
        if kind != "table":
            if len(segments) == 1:
                return warehouse_object(governed_settings(), segments[0])
            uuid = await self.namespace_uuid(segments)
            return None if uuid is None else fga_ids.namespace_object(uuid)
        resolved = await self.table(segments)
        if resolved.location is None:
            return None
        return fga_ids.table_object(resolved.uuid or uuid_of("table", segments))


def _wire(client: TestClient) -> MagicMock:
    """Turn sign-in and authorization on, with every caller the person `dex~alice`. Returns the OpenFGA client."""
    app_of(client).dependency_overrides[request_settings] = lambda: governed_settings()
    double = app_of(client).dependency_overrides[get_namespace]()
    double.describe_namespace.side_effect = _described_namespace
    app_of(client).dependency_overrides[get_resolver] = lambda: _DoubleResolver(double, app_of(client).state.database)
    verifier = MagicMock()
    verifier.verify.return_value = person()
    app_of(client).state.oidc = verifier
    fga_client = MagicMock()  # sentinel; the faked fga.* functions below ignore it
    fga_client.close = AsyncMock()  # closed by the lifespan on shutdown
    app_of(client).state.fga = fga_client
    return fga_client


def _fake_check(captured: list[dict], *, allow: bool):
    async def fake_check(_client: object, *, user: str, relation: str, obj: str, **_kw: object) -> bool:
        captured.append({"user": user, "relation": relation, "obj": obj})
        return allow

    return fake_check


class _BatchOpenFga:
    """An OpenFGA client that allows every object but those in `unanswered`.

    Those come back as the SDK gives an item the server could not evaluate: `allowed=False` with a `CheckError`.
    """

    def __init__(self, unanswered: set[str]) -> None:
        self._unanswered = unanswered
        self.asked: list[str] = []

    async def batch_check(self, body: ClientBatchCheckRequest, options: dict | None = None) -> ClientBatchCheckResponse:
        del options
        result = []
        for item in body.checks:
            self.asked.append(item.object)
            error = CheckError(input_error="validation_error", message="relation not found in the pinned model") if item.object in self._unanswered else None
            # The SDK returns the batch item as `request`, though its annotation says ClientTuple.
            result.append(
                ClientBatchCheckSingleResponse(allowed=error is None, request=cast("ClientTuple", item), correlation_id=item.correlation_id or "", error=error)
            )
        return ClientBatchCheckResponse(result)

    async def close(self) -> None:
        return None


_TWO_TABLE_COMMIT = {
    "operations": [{"create_table_version": {"id": ["lance_catalog", "db1", t], "version": 2, "manifest_path": "_versions/2.manifest"}} for t in ("a", "b")],
}


def test_batch_commit_answers_503_when_openfga_cannot_answer_an_item(client: TestClient, fake_ns: MagicMock) -> None:
    """An item OpenFGA could not evaluate is no denial: the caller may hold a grant on the table."""
    _wire(client)
    app_of(client).state.fga = _BatchOpenFga(unanswered={_table("lance_catalog$db1$b")})

    resp = client.post("/v1/table/batch-commit", json=_TWO_TABLE_COMMIT, headers={"Authorization": "Bearer t"})

    assert resp.status_code == 503, f"an unanswered item was refused as a permission: {resp.status_code} {resp.text}"
    fake_ns.batch_commit_tables.assert_not_called()


def test_fail_closed_when_fga_client_missing(client: TestClient, fake_ns: MagicMock, monkeypatch) -> None:
    fake_ns.describe_table.return_value = DescribeTableResponse(location="s3://x")
    _wire(client)
    # The start leaves None here when it cannot build a client.
    app_of(client).state.fga = None

    # The check must never be reached.
    def boom(*_a: object, **_k: object):
        raise AssertionError("fga_reads.check must not be called when the client is missing")

    monkeypatch.setattr(fga_reads, "check", boom)

    resp = client.post("/v1/table/lance_catalog$db1$users/describe", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 503
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["code"] == 17  # SERVICE_UNAVAILABLE


def test_authz_decision_emits_an_audit_event(
    client: TestClient, fake_ns: MagicMock, monkeypatch, claim_described: Callable[[str], str], caplog: pytest.LogCaptureFixture
) -> None:
    # An allowed request is recorded as well as a denied one.
    import logging

    from lakehouse.governed.audit import AUDIT_LOGGER

    fake_ns.describe_table.return_value = DescribeTableResponse(location="s3://x")
    minted = claim_described("lance_catalog$db1$users")
    _wire(client)
    monkeypatch.setattr(fga_reads, "check", _fake_check([], allow=True))

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        resp = client.post("/v1/table/lance_catalog$db1$users/describe", headers={"Authorization": "Bearer t"})

    assert resp.status_code == 200
    events = [r.__dict__ for r in caplog.records if r.__dict__.get("audit.action") == "authz" and r.__dict__.get("audit.relation") == "can_get_metadata"]
    assert events, "the authz gate emitted no audit event"
    assert events[0]["audit.outcome"] == "allow"
    assert events[0]["audit.subject"] == "dex~alice"
    assert events[0]["audit.resource"] == f"table:{minted}"


def test_access_list_fails_closed_when_enumeration_hits_an_fga_outage(client: TestClient, monkeypatch) -> None:
    """A partial or empty list would read as "nobody has access"."""
    _wire(client)
    monkeypatch.setattr(fga_reads, "check", _fake_check([], allow=True))

    async def down(_c: object, **_kw: object) -> fga_reads.UserListing:
        raise ServiceUnavailableError("authorization service unavailable")

    monkeypatch.setattr(fga_reads, "list_users", down)

    resp = client.post("/management/v1/table/lance_catalog$db1$users/access/list", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 503


def test_access_list_reports_truncation_instead_of_silently_shortening(client: TestClient, monkeypatch) -> None:
    """OpenFGA stops at a maximum number of holders or at its deadline. Not told so, a reviewer would take the missing ones to have no access.

    Each relation is listed by a call of its own, so one can be cut off while the others are complete.
    """
    _wire(client)
    monkeypatch.setattr(fga_reads, "check", _fake_check([], allow=True))

    async def fake_list_users(_c: object, *, relation: str, obj: str, **_kw: object) -> fga_reads.UserListing:
        # Only one relation is cut off, so a flag on the whole answer would not pass.
        cut = relation == "can_read_data"
        return fga_reads.UserListing(users=["user:dex~alice"], truncated=cut, timed_out=cut)

    monkeypatch.setattr(fga_reads, "list_users", fake_list_users)

    resp = client.post("/management/v1/table/lance_catalog$db1$users/access/list", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True, "the roll-up must flag a review that is missing holders"
    by_relation = {g["relation"]: g for g in body["grants"]}
    assert by_relation["can_read_data"]["truncated"] is True
    # The other relations are complete.
    others = [g for r, g in by_relation.items() if r != "can_read_data"]
    assert others, "expected more than one can_* relation on table"
    assert all(g["truncated"] is False for g in others), [g["relation"] for g in others if g["truncated"]]
