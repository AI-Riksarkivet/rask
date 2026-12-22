"""What a caller is told when OpenFGA cannot be asked or refuses a write, and what it is sent.

When the network fails, the SDK raises aiohttp's and the system's own errors, which are no `ApiException`.
"""

import asyncio
import contextlib
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from lance_namespace import ServiceUnavailableError
from openfga_sdk import ApiException, OpenFgaClient
from openfga_sdk.client.models import ClientTuple, ClientWriteRequest, ClientWriteResponse
from openfga_sdk.models import CheckResponse, ListObjectsResponse, ListUsersResponse, ReadRequestTupleKey, ReadResponse

from lakehouse.governed import fga_ids, fga_provision, fga_reads, fga_resilience, fga_writes
from tests.fga_answers import answer


@pytest.mark.parametrize(
    ("fault", "asked"),
    [
        pytest.param(aiohttp.ClientConnectionError("refused"), 2, id="the-connection-dropped"),
        pytest.param(TimeoutError(), 2, id="no-answer-in-time"),
        pytest.param(ConnectionRefusedError(), 2, id="refused-by-the-host"),
        pytest.param(ValueError("not a transport error"), 1, id="a-defect-of-the-call"),
    ],
)
def test_a_check_the_network_dropped_is_asked_again_and_a_defect_is_not(fault: Exception, asked: int) -> None:
    class _FailsOnce:
        calls = 0

        async def check(self, body: object, options: object = None) -> CheckResponse:
            del body, options
            self.calls += 1
            if self.calls == 1:
                raise fault
            return answer({"allowed": True}, CheckResponse)

    client = _FailsOnce()
    retry = fga_resilience.RetryPolicy(attempts=2, backoff_seconds=0.0, max_backoff_seconds=0.0)

    with contextlib.suppress(ValueError):
        assert asyncio.run(fga_reads.check(cast(OpenFgaClient, client), user="dex~alice", relation="can_read_data", obj="table:t", retry=retry)) is True

    assert client.calls == asked


def test_list_users_extracts_subjects_and_wildcard() -> None:
    # "*" is a grant to everybody, which an access review must show.
    class _Client:
        async def list_users(self, body: object, options: object = None) -> ListUsersResponse:
            del body
            return answer(
                {"users": [{"object": {"type": "user", "id": "bob"}}, {"object": {"type": "user", "id": "alice"}}, {"wildcard": {"type": "user"}}]},
                ListUsersResponse,
            )

    result = asyncio.run(fga_reads.list_users(cast(OpenFgaClient, _Client()), relation="reader", obj="table:t", deadline_seconds=3))
    assert result.users == ["*", "alice", "bob"]


class _TransactionalStore:
    """An OpenFGA store whose `Write` is one transaction, as the real one's is.

    A tuple it already holds refuses the whole batch with a 400, unless the write says `on_duplicate_writes=IGNORE` and the
    server is new enough to honour it: then the rest of the batch lands.
    """

    def __init__(self, existing: set[tuple[str, str, str]], *, honours_conflict: bool = True, raced: bool = False) -> None:
        self.tuples = set(existing)
        self.honours_conflict = honours_conflict
        self.raced = raced
        self.write_calls: list[int] = []  # batch size per call

    async def write(self, request: ClientWriteRequest, options: dict[str, object] | None = None) -> object:
        batch = [(t.user, t.relation, t.object) for t in request.writes or []]
        self.write_calls.append(len(batch))
        if self.raced:
            # What OpenFGA on a SQL database answers when another transaction inserts the same tuple while this one runs:
            # this one is rolled back whole and the other's tuple stands.
            self.raced = False
            self.tuples.update(batch)
            raise ApiException(
                status=409, reason="transactional write failed due to conflict: one or more tuples to write were inserted by another transaction"
            )
        conflict = (options or {}).get("conflict")
        ignore_duplicates = self.honours_conflict and getattr(conflict, "on_duplicate_writes", None) is not None
        dupes = [t for t in batch if t in self.tuples]
        if dupes and not ignore_duplicates:
            raise ApiException(
                status=400,
                reason=f"cannot write a tuple which already exists: {dupes[0]}: invalid write input",
            )
        self.tuples.update(batch)
        return ClientWriteResponse(writes=[], deletes=[])

    async def read(self, body: ReadRequestTupleKey, options: dict[str, object] | None = None) -> ReadResponse:
        del options
        found = [
            {"key": {"user": u, "relation": r, "object": o}, "timestamp": "2026-12-04T00:00:00Z"}
            for u, r, o in self.tuples
            if (u, r, o) == (body.user, body.relation, body.object)
        ]
        return answer({"tuples": found, "continuation_token": ""}, ReadResponse)


def test_write_tuples_lands_siblings_when_one_tuple_already_exists() -> None:
    """Somebody who already administers the project creates a warehouse in it. OpenFGA refuses a whole batch over the one
    tuple it holds, and the creator would be left without the owner grant."""
    seeded = ("user:alice", "admin", "project:acme")
    store = _TransactionalStore({seeded})
    owner = ClientTuple(user="user:alice", relation="owner", object="warehouse:wh-a")
    parent = ClientTuple(user="project:acme", relation="project", object="warehouse:wh-a")
    dupe = ClientTuple(user="user:alice", relation="admin", object="project:acme")

    asyncio.run(
        fga_writes.write_tuples(
            cast(OpenFgaClient, store),
            [owner, parent, dupe],
            actor="test",
            origin="admin_api",
            retry=fga_resilience.RetryPolicy(attempts=1, backoff_seconds=0.0, max_backoff_seconds=0.0),
        )
    )

    assert ("user:alice", "owner", "warehouse:wh-a") in store.tuples, "the owner grant was dropped because a SIBLING tuple already existed"
    assert ("project:acme", "project", "warehouse:wh-a") in store.tuples
    assert store.write_calls == [3]


def test_a_write_another_transaction_raced_is_sent_again_and_lands() -> None:
    """Two identical grants are made at once. OpenFGA rolls one back with a 409, so nothing of it was written."""
    owner = ClientTuple(user="user:alice", relation="owner", object="warehouse:wh-a")
    store = _TransactionalStore(set(), raced=True)

    asyncio.run(
        fga_writes.write_tuples(
            cast(OpenFgaClient, store),
            [owner],
            actor="test",
            origin="admin_api",
            retry=fga_resilience.RetryPolicy(attempts=2, backoff_seconds=0.0, max_backoff_seconds=0.0),
        )
    )

    assert (store.tuples, store.write_calls) == ({("user:alice", "owner", "warehouse:wh-a")}, [1, 1])


def test_a_server_too_old_for_the_conflict_option_fails_closed() -> None:
    """Such a server refuses the whole batch over a duplicate, so an answer of success could leave the other grants unwritten."""
    store = _TransactionalStore({("user:alice", "owner", "warehouse:wh-a")}, honours_conflict=False)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(
            fga_writes.write_tuples(
                cast(OpenFgaClient, store),
                [ClientTuple(user="user:alice", relation="owner", object="warehouse:wh-a")],
                actor="test",
                origin="admin_api",
                retry=fga_resilience.RetryPolicy(attempts=1, backoff_seconds=0.0, max_backoff_seconds=0.0),
            )
        )
    assert store.tuples == {("user:alice", "owner", "warehouse:wh-a")}, "a failed write mutated the store"


@pytest.mark.parametrize(
    ("table_id", "expected"),
    [
        ("$", None),  # the root namespace
        ("db1", None),
        ("a$b$c", "a$b"),
    ],
)
def test_parent_namespace_id_root_and_nesting(table_id: str, expected: str | None) -> None:
    assert fga_ids.parent_namespace_id(table_id) == expected


class _CapturingList:
    """Records each ListObjects request."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def list_objects(self, request: Any, options: Any = None) -> object:
        self.requests.append(request)
        return answer({"objects": ["table:acme_gold_catalog"]}, ListObjectsResponse)


def test_list_fga_user_objects_sends_a_userset_verbatim() -> None:
    """An estate admin asks what a role's members may reach. A `user:` put before the subject would ask about somebody else."""
    client = _CapturingList()
    asyncio.run(
        fga_reads.list_fga_user_objects(
            cast(OpenFgaClient, client),
            fga_user="role:project_admin#member",
            relation="can_get_metadata",
            object_type="table",
            deadline_seconds=3,
        )
    )
    assert [r.user for r in client.requests] == ["role:project_admin#member"]


def test_a_client_whose_token_cannot_be_read_fails_closed_and_names_no_file(tmp_path: Path) -> None:
    """The caller gets the same 503 as for any other failure to ask, and the file's path stays in the log."""
    token = tmp_path / "token"
    token.write_text("projected")

    async def ask() -> None:
        async with fga_provision.make_client("http://127.0.0.1:1", "01HZX0000000000000000000ST", "01HZX0000000000000000000MD", token_file=str(token)) as client:
            token.unlink()
            await fga_reads.check(client, user="dex~alice", relation="can_read_data", obj="table:t", retry=fga_resilience.ONE_ATTEMPT)

    with pytest.raises(ServiceUnavailableError) as refused:
        asyncio.run(ask())

    assert str(refused.value) == "authorization service unavailable"
