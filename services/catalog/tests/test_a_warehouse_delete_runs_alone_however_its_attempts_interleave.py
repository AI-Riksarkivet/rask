"""A warehouse's delete runs alone however its attempts interleave (ADR 0230 §1, `catalog.services.delete_runs`): a model
of its lease, checked by hypothesis against the real delete door.

Two deletes at once stand for two replicas: each request's attempt is arbitrated by the warehouse's row in the catalog's
database, which both replicas share. Each delete parks at every renew (`DeleteRun.require_running`, asked before every
step that changes another store) until the machine lets it take that step, and the lease clock is the row's
``deleting_since``, aged past the lease as a request taken for dead leaves it.

Actions: a delete starts; a running delete takes its next step; the lease of the attempt marking the row passes; a
request dies mid-way, never handing back; a step fails and hands the delete back. Invariants, after every action:

1. every delete answers 200, or 409 code 14, or, where a step of its own failed, 503 code 17 naming what landed;
2. an attempt no longer marking the row takes no further step;
3. once a delete answered 200, the warehouse has ended and no grant on it, its namespace or its table is left;
4. the row is marked only by an attempt whose request has not answered, and a delete started while no attempt marks
   it, or while the one that does is past its lease, takes the delete over.
"""

import asyncio
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from secrets import token_hex

import httpx2
import psycopg
import pyarrow as pa
import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.services.row_holds import DeleteRun
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


ROOT = "root"

#: How long the machine waits for a released request to park again or answer before it calls the request hung.
_WAIT_SECONDS = 60

#: How long a delete stays parked at most: longer than any example runs, and bounded, so a broken machine fails.
_PARKED_SECONDS = 280

#: The requests one warehouse holds unanswered at most: two being stepped, and those taken for dead beside them.
_MOST_REQUESTS = 4


class _Mark(BaseModel):
    """The delete's mark on the warehouse's row: its attempt, whether that is past the lease, and whether the warehouse
    has ended."""

    model_config = ConfigDict(frozen=True)

    attempt: str | None
    past_lease: bool
    ended: bool


class _Gates:
    """Where each attempt parks before a renew, and the renews each attempt passed, in order."""

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.parked: dict[str, threading.Event] = {}
        self.failing: set[str] = set()
        self.passed: list[str] = []

    async def at_renew(self, run: DeleteRun, renew: Callable[[DeleteRun], Awaitable[None]]) -> None:
        release = threading.Event()
        with self.changed:
            self.parked[run.attempt] = release
            self.changed.notify_all()
        # Until the machine releases it: a request taken for dead stays parked for the rest of its example.
        assert await asyncio.to_thread(release.wait, _PARKED_SECONDS), "the machine never released a parked delete"
        with self.changed:
            fails = run.attempt in self.failing
            self.failing.discard(run.attempt)
        if fails:
            raise ServiceUnavailableError("the store did not answer this step")
        await renew(run)
        with self.changed:
            self.passed.append(run.attempt)

    def release(self, attempt: str, *, failing: bool = False) -> None:
        with self.changed:
            if failing:
                self.failing.add(attempt)
            self.parked.pop(attempt).set()

    def answered(self, _answer: Future[httpx2.Response]) -> None:
        """Wake the machine: a request answered, which no renew announces."""
        with self.changed:
            self.changed.notify_all()

    def wait_until(self, done: Callable[[], bool]) -> None:
        with self.changed:
            assert self.changed.wait_for(done, timeout=_WAIT_SECONDS), "a delete neither parked again nor answered"


class _Request(BaseModel):
    """One delete request: its answer once it has one, the attempt it runs once its mark landed, whether it died, and
    whether the machine failed a step of it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    answer: SkipValidation[Future[httpx2.Response]]
    attempt: str | None = None
    dead: bool = False
    failed: bool = False


def _uuid(client: GovernedCatalog, kind: str, name: str) -> str:
    described = client.client.post(f"/v1/{kind}/{name}/describe", json={}, headers=client.bearer(ROOT))
    assert described.status_code == 200, described.text
    return described.json()["properties"]["rask.uuid"]


def _marked(url: str, warehouse_id: str) -> _Mark:
    """The mark on the warehouse's row, read off the catalog's database."""
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT deleting_attempt, coalesce(deleting_since <= clock_timestamp() - interval '15 minutes', false), deleted_at IS NOT NULL"
            " FROM rask.warehouses WHERE id = %s",
            (warehouse_id,),
        ).fetchone()
    assert row is not None, f"no row of {warehouse_id}: a delete that keeps the bytes keeps the row"
    return _Mark(attempt=row[0], past_lease=row[1], ended=row[2])


@pytest.fixture
def two_connections(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> PostgresDatabase:
    """The catalog's pool at two connections, for two deletes held at once; asked for before the catalog, which reads it as
    it starts."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    return catalog_database


@pytest.fixture
def estate(two_connections: PostgresDatabase, governed_catalog: GovernedCatalog) -> GovernedCatalog:
    """The catalog with ``root`` its estate admin and the project ``acme``."""
    del two_connections
    governed_catalog.store.write((governed_catalog.person(ROOT), "admin", "estate:rask"))
    made = governed_catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=governed_catalog.bearer(ROOT))
    assert made.status_code == 200, made.text
    return governed_catalog


def test_a_warehouse_delete_runs_alone_however_its_attempts_interleave(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    gates = _Gates()
    renew = DeleteRun.require_running

    async def parked_renew(run: DeleteRun) -> None:
        await gates.at_renew(run, renew)

    monkeypatch.setattr(DeleteRun, "require_running", parked_renew)
    admin = estate.bearer(ROOT)
    url = catalog_database.url

    class Deletes(RuleBasedStateMachine):
        def __init__(self) -> None:
            super().__init__()
            self.pool = ThreadPoolExecutor(max_workers=_MOST_REQUESTS)
            self._make_a_warehouse()

        def _make_a_warehouse(self) -> None:
            """A warehouse holding a namespace and a table, no delete of it started."""
            self.warehouse = f"wh-{token_hex(4)}"
            body = {"id": self.warehouse, "project": "acme", "bucket": f"lake-{token_hex(4)}"}
            made = estate.client.post("/management/v1/warehouses", json=body, headers=admin)
            assert made.status_code == 200, made.text
            assert estate.client.post(f"/v1/namespace/{self.warehouse}$ns/create", json={}, headers=admin).status_code == 200
            rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
            table = estate.client.post(f"/v1/table/{self.warehouse}$ns$t/create", content=rows, headers={**admin, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
            assert table.status_code == 200, table.text
            self.objects = {
                f"warehouse:{self.warehouse}",
                f"namespace:{_uuid(estate, 'namespace', f'{self.warehouse}$ns')}",
                f"table:{_uuid(estate, 'table', f'{self.warehouse}$ns$t')}",
            }
            self.requests: list[_Request] = []
            self.cutoff: dict[str, int] = {}
            self.ended = False

        def _parked_or_answered(self, request: _Request) -> None:
            """Wait until ``request`` parks at its next renew or answers. Requests start one at a time, so an attempt no
            request runs yet is the one ``request`` just marked the row with."""
            running = {other.attempt for other in self.requests}

            def parked() -> list[str]:
                return [attempt for attempt in gates.parked if (attempt == request.attempt if request.attempt else attempt not in running)]

            gates.wait_until(lambda: request.answer.done() or bool(parked()))
            if request.attempt is None and (begun := parked()):
                request.attempt = begun[0]

        def _unanswered(self) -> list[_Request]:
            return [request for request in self.requests if not request.answer.done()]

        def _steppable(self) -> list[_Request]:
            return [request for request in self._unanswered() if not request.dead and request.attempt in gates.parked]

        @precondition(lambda self: not self.ended and len(self._steppable()) < 2 and len(self._unanswered()) < _MOST_REQUESTS)
        @rule()
        def start(self) -> None:
            mark = _marked(url, self.warehouse)
            answer = self.pool.submit(estate.client.delete, f"/management/v1/warehouses/{self.warehouse}", params={"cascade": "true"}, headers=admin)
            answer.add_done_callback(gates.answered)
            request = _Request(answer=answer)
            self.requests.append(request)
            self._parked_or_answered(request)
            if mark.attempt is None or mark.past_lease:
                # Invariant 4: no attempt runs the delete within its lease, so this one takes it.
                assert request.attempt is not None, request.answer.result().text

        # One step in eight fails: a failure answers its request, so more of them would end most deletes before a second
        # one meets them.
        @precondition(lambda self: bool(self._steppable()))
        @rule(data=st.data(), failing=st.sampled_from([False] * 7 + [True]))
        def step(self, data: st.DataObject, failing: bool) -> None:
            request = data.draw(st.sampled_from(self._steppable()))
            assert request.attempt is not None
            request.failed = request.failed or failing
            gates.release(request.attempt, failing=failing)
            self._parked_or_answered(request)

        @precondition(lambda self: self.ended)
        @rule()
        def another_warehouse_is_made(self) -> None:
            """Go on with a warehouse of its own once this one's delete is done, its other requests answered first."""
            self._let_every_request_answer()
            self._make_a_warehouse()

        @precondition(lambda self: _marked(url, self.warehouse).attempt is not None)
        @rule()
        def lease_passes(self) -> None:
            with psycopg.connect(url, autocommit=True) as connection:
                connection.execute("UPDATE rask.warehouses SET deleting_since = deleting_since - interval '1 hour' WHERE id = %s", (self.warehouse,))

        @precondition(lambda self: bool(self._steppable()))
        @rule(data=st.data())
        def dies(self, data: st.DataObject) -> None:
            data.draw(st.sampled_from(self._steppable())).dead = True

        @invariant()
        def answers_and_marks_hold(self) -> None:
            mark = _marked(url, self.warehouse)
            for request in self.requests:
                if not request.answer.done():
                    continue
                answered = request.answer.result()
                code = answered.json().get("code") if answered.status_code != 200 else None
                # Invariant 1.
                expected = {(503, 17)} if request.failed else {(200, None), (409, 14)}
                assert (answered.status_code, code) in expected, answered.text
                if answered.status_code == 200:
                    self.ended = True
            unanswered = {request.attempt for request in self._unanswered() if request.attempt}
            # Invariant 4: the mark is an unanswered attempt's, or none.
            assert mark.attempt is None or mark.attempt in unanswered, (mark, unanswered)
            # Invariant 2: an attempt that no longer marks the row takes no step after it lost the mark.
            for attempt in {request.attempt for request in self.requests if request.attempt}:
                if attempt != mark.attempt:
                    self.cutoff.setdefault(attempt, len(gates.passed))
            for attempt, cutoff in self.cutoff.items():
                assert attempt not in gates.passed[cutoff:], f"attempt {attempt} stepped after another took its delete"
            if self.ended:
                # Invariant 3.
                assert mark.ended, "a delete answered 200 and the warehouse stands"
                assert not {held for held in estate.store.tuples() if held[2] in self.objects}, "a grant outlived the delete"

        def teardown(self) -> None:
            self._let_every_request_answer()
            self.pool.shutdown()

        def _let_every_request_answer(self) -> None:
            """Let each request still parked, those taken for dead included, run to its answer, and judge them all."""
            while unanswered := self._unanswered():
                for request in unanswered:
                    if request.attempt in gates.parked:
                        gates.release(request.attempt)
                    self._parked_or_answered(request)
            self.answers_and_marks_hold()

    # Few examples of many actions: making the estate's objects is the cost, and a takeover needs a delete started, its
    # lease passed, another started and the first stepped again. No shrinking: it replays whole examples for longer than
    # the lane's per-test ceiling (300 s), which would end the run before the failing actions are printed.
    phases = (Phase.explicit, Phase.reuse, Phase.generate)
    run_state_machine_as_test(
        Deletes, settings=settings(max_examples=5, stateful_step_count=50, deadline=None, phases=phases, suppress_health_check=[HealthCheck.too_slow])
    )
