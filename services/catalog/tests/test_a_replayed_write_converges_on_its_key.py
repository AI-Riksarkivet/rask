"""A retried write must converge on the caller's key instead of re-executing.

THE DEFECT THIS CLOSES (§ Q17-32). A retrying client replays a write door's failure, and a 500 raised AFTER the write
(the schema read-back, an announcement) is replayed with nothing to converge it: with `mode=Create` the replays answer
AlreadyExists, a successful create surfacing as a 409 nobody can tell from a name collision; with `mode=Overwrite` each
replay re-executes the destructive path.

THE KEY IS OPTIONAL, AND THAT IS A SPEC CONSTRAINT RATHER THAN A COMPROMISE. The Lance Namespace spec defines no
`Idempotency-Key`, and a stock Lance client must work with no rask SDK. A caller that sends one gets convergence; one
that does not is exactly where it was.

A key is a row of the catalog's database (``rask.idempotency_keys``). The claims run on a real Postgres, on a pool of
four connections, so attempts racing for one key race in the database as two replicas' do; a race whose outcome turns on
the row's lock is staged by holding that lock until both claims wait on it. A lease that ran out is one whose
``held_until`` the test moves into the past on the database's own clock, the only clock a lease is judged by.
"""

import asyncio
import os
import tracemalloc
import uuid
from collections.abc import AsyncIterator, Awaitable
from datetime import timedelta
from pathlib import Path
from typing import Any

import lance
import psycopg
import pyarrow as pa
import pytest
import pytest_asyncio
from lance_namespace import LanceNamespace, RegisterTableRequest, connect

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services import idempotency_records
from catalog.services.idempotency_records import Captured, InFlightError, Intent, KeyAttempt, KeyBinding, KeyReusedError, Replay, TakenOver
from lakehouse.database import Database, open_database
from lakehouse.naming import UUID_PROPERTY
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.postgres_fixtures import pool_settings
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


SCOPE = "acme"
KEY = uuid.UUID("0b6f3f0e-5c7a-4a43-9d6e-2f1c8a9b7e10")
CREATE = KeyBinding(endpoint="POST /v1/table/{id}/create", target="db$t")
DIGEST = "0" * 64
LIFETIME = timedelta(days=1)
CAPTURED = Captured(name="db$t", object="table:0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07")


@pytest_asyncio.fixture
async def keys(postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path: Path) -> AsyncIterator[Database]:
    """The catalog's pool on this test's database, of four connections, so claims sent together race in the database."""
    settings = pool_settings(postgres, postgres_database, tmp_path / "credential", catalog_credential, role=ROLES.catalog)
    database = open_database(settings.model_copy(update={"database_pool_size": 4}), application_name=DATABASE_APPLICATION_NAME)
    try:
        yield database
    finally:
        await database.dispose()


def _attempt(name: str) -> KeyAttempt:
    return KeyAttempt(scope=SCOPE, key=KEY, attempt=name)


async def _claim(database: Database, attempt: str, *, digest: str = DIGEST) -> Replay | TakenOver | None:
    return await idempotency_records.claim(database, _attempt(attempt), binding=CREATE, digest=digest, captured=CAPTURED, lifetime=LIFETIME)


async def _outcome(claim: Awaitable[object]) -> object:
    """What ``claim`` answered, or the type of the refusal it raised for a key another attempt holds."""
    try:
        return await claim
    except InFlightError as refused:
        return type(refused)


def _lease_runs_out(database: PostgresDatabase) -> None:
    """The lease on the key's row ends now on the database's clock, as one an attempt stopped renewing does."""
    with psycopg.connect(database.url, autocommit=True) as owner:
        owner.execute("UPDATE rask.idempotency_keys SET held_until = clock_timestamp() - interval '1 second' WHERE key = %s", (KEY,))


async def _plan(database: Database, attempt: str, version: int) -> frozenset[int]:
    async with database.filing() as session:
        return await idempotency_records.plan(session, _attempt(attempt), version=version)


class TestOneAttemptHoldsAKey:
    @pytest.mark.asyncio
    async def test_of_attempts_sent_together_on_a_fresh_key_one_runs_and_the_others_wait(self, keys: Database) -> None:
        claims = await asyncio.gather(*(_outcome(_claim(keys, f"attempt-{n}")) for n in range(4)))

        assert sorted(map(str, claims)) == sorted(["None", *[str(InFlightError)] * 3]), claims

    @pytest.mark.asyncio
    async def test_two_takeovers_of_a_lost_attempt_run_once_and_carry_what_it_left(self, keys: Database, postgres_database: PostgresDatabase) -> None:
        """An attempt that ended in a fault holds its key no longer, so a resend takes it over at once. Of two resends that
        read the lost attempt's row together one takes it over, told what the lost attempt captured, intended and planned;
        the other waits. Both are held on the row's lock until each has read it, so the race is run on every run."""
        intent = Intent(evidence=[], answer=Replay(status=200, body={"ok": True}))
        assert await _claim(keys, "lost") is None
        await idempotency_records.intend(keys, _attempt("lost"), intent)
        assert await _plan(keys, "lost", 5) == {5}
        await idempotency_records.mark_lost(keys, _attempt("lost"))

        with psycopg.connect(postgres_database.url) as holder:
            holder.execute("SELECT 1 FROM rask.idempotency_keys WHERE key = %s FOR UPDATE", (KEY,))
            racing = asyncio.gather(_outcome(_claim(keys, "one")), _outcome(_claim(keys, "two")))
            await asyncio.to_thread(until_waiting_on_a_lock, postgres_database, 2)
        claims = await racing

        taken = [claim for claim in claims if isinstance(claim, TakenOver)]
        assert taken == [TakenOver(intent=intent, captured=CAPTURED)], claims
        assert claims.count(InFlightError) == 1, claims
        winner = "one" if isinstance(claims[0], TakenOver) else "two"
        assert await _plan(keys, winner, 9) == {5, 9}, "the takeover must look for the lost attempt's commit at the version it planned"

    @pytest.mark.asyncio
    async def test_a_lease_runs_until_renewed_and_its_attempt_once_taken_over_changes_nothing(
        self, keys: Database, postgres_database: PostgresDatabase
    ) -> None:
        """A running attempt renews its lease, so a resend waits; once the lease ran out unrenewed (its pod died) a resend
        takes the key over, and the first attempt can then neither renew, record an intent, plan a commit, answer nor give it
        back."""
        assert await _claim(keys, "first") is None
        _lease_runs_out(postgres_database)
        assert await idempotency_records.renew(keys, _attempt("first"))
        with pytest.raises(InFlightError):
            await _claim(keys, "second")

        _lease_runs_out(postgres_database)
        assert isinstance(await _claim(keys, "second"), TakenOver)

        assert not await idempotency_records.renew(keys, _attempt("first"))
        with pytest.raises(InFlightError):
            await idempotency_records.intend(keys, _attempt("first"), Intent(evidence=[], answer=Replay(status=200)))
        with pytest.raises(InFlightError):
            await _plan(keys, "first", 3)
        assert not await idempotency_records.record_outcome(keys, _attempt("first"), status=200, body={"ok": True}, lifetime=LIFETIME)
        await idempotency_records.release(keys, _attempt("first"))
        with pytest.raises(InFlightError):
            await _claim(keys, "third")


class TestAKeyIsBoundToItsRequest:
    @pytest.mark.asyncio
    async def test_a_key_given_back_is_taken_by_the_corrected_request_and_bound_to_it(self, keys: Database) -> None:
        """[[LH-487]], XC-219. A claim given back was refused before it wrote, so the caller's corrected request takes the
        key under its own digest; the key then refuses the request it was given back by."""
        corrected = "1" * 64
        assert await _claim(keys, "refused") is None
        await idempotency_records.release(keys, _attempt("refused"))

        assert await _claim(keys, "corrected", digest=corrected) is None
        assert await _plan(keys, "corrected", 9) == {9}
        await idempotency_records.record_outcome(keys, _attempt("corrected"), status=200, body={"ok": True}, lifetime=LIFETIME)

        with pytest.raises(KeyReusedError, match="different request"):
            await _claim(keys, "third")
        assert await _claim(keys, "third", digest=corrected) == Replay(status=200, body={"ok": True})

    @pytest.mark.asyncio
    async def test_a_key_under_which_a_commit_was_planned_is_never_given_back(self, keys: Database, postgres_database: PostgresDatabase) -> None:
        """An attempt refused after it planned a commit (a planned version it cannot read) may have committed, so its key
        is not given back: another request under it is refused, and its resend takes it over to look at what was planned,
        each version recorded once."""
        assert await _claim(keys, "refused") is None
        assert await _plan(keys, "refused", 5) == {5}
        await idempotency_records.release(keys, _attempt("refused"))

        with pytest.raises(KeyReusedError, match="different request"):
            await _claim(keys, "other", digest="1" * 64)
        assert isinstance(await _claim(keys, "resend"), TakenOver)
        assert await _plan(keys, "resend", 5) == {5}
        assert await _plan(keys, "resend", 6) == {5, 6}
        with psycopg.connect(postgres_database.url) as owner:
            row = owner.execute("SELECT planned_versions FROM rask.idempotency_keys WHERE key = %s", (KEY,)).fetchone()
        assert row == ([5, 6],)


TABLE = "/v1/table/lance_catalog$db$t"
FIRST_KEY = "0b6f3f0e-5c7a-4a43-9d6e-2f1c8a9b7e11"
_RENAME = {"new_table_name": "moved"}
#: Whatever the store holds under a trash record's key, once it is no record.


def _rows(*ids: int) -> bytes:
    from lakehouse.arrow_ipc import encode_arrow_stream

    return encode_arrow_stream(pa.table({"id": pa.array(list(ids), pa.int64())}))


def _keyed(catalog: Any, who: str, key: str | None, door: str, query: dict[str, str], body: dict[str, Any] | None, *, table: str = TABLE) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE

    headers = {**catalog.bearer(who), **({"Idempotency-Key": key} if key else {})}
    if door == "create":
        return catalog.client.post(f"{table}/create", params=query, content=_rows(1), headers={**headers, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    if door == "namespace-create":
        return catalog.client.post(f"{table}/create", params=query, json=body, headers=headers)
    if door == "undrop":
        return catalog.client.post(f"/management{table}/undrop", params=query, headers=headers)
    return catalog.client.post(f"{table}/{door}", params=query, json=body, headers=headers)


#: What the drop's warning says of a stamp the store failed, by the case that fails it.
def _seen(answer: Any) -> tuple[int, dict[str, Any]]:  # noqa: ANN401 — an httpx response
    """What a caller is told, less the per-request ``instance`` a problem names."""
    return answer.status_code, {name: value for name, value in answer.json().items() if name != "instance"}


@pytest.mark.parametrize(
    ("case", "door", "query", "body"),
    [
        pytest.param("answered", "drop", {}, None, id="1-a-recoverable-drop-answered"),
        pytest.param("lost", "drop", {}, None, id="2-a-recoverable-drop-whose-answer-was-lost"),
        pytest.param("answered", "deregister", {}, {}, id="3-a-deregister-which-takes-the-grants"),
        pytest.param("answered", "rename", {}, _RENAME, id="4-a-rename-answered"),
        pytest.param("no-record", "drop", {}, None, id="5-a-caller-holding-no-record"),
        pytest.param("another-caller", "drop", {}, None, id="6-another-caller-presenting-the-key"),
        pytest.param("revoked", "drop", {}, None, id="7-the-caller-after-their-grants-went"),
        pytest.param("answered", "drop", {"purge": "true"}, None, id="8-a-destroying-drop-answered"),
        pytest.param("retired-by-another", "drop", {}, None, id="9-another-request-dropped-it-first"),
        pytest.param("died-before-the-change", "create", {}, None, id="10-a-create-lost-before-it-changed-anything"),
        pytest.param("lost", "restore", {}, {"version": 1}, id="11-a-restore-whose-answer-was-lost"),
        pytest.param("lost", "namespace-create", {}, {}, id="12-a-namespace-create-whose-answer-was-lost"),
        pytest.param("died-before-the-detach", "drop", {}, None, id="13-a-drop-lost-after-its-mark-before-its-detach"),
        pytest.param("refused-first", "drop", {}, None, id="14-a-drop-refused-then-dropped-by-another"),
        pytest.param("another-door", "drop", {}, None, id="15-the-key-on-another-door"),
        pytest.param("another-request", "drop", {}, None, id="16-the-key-with-another-request"),
        pytest.param("another-name", "drop", {}, None, id="17-the-key-on-another-name"),
        pytest.param("lost", "rename", {}, _RENAME, id="18-a-rename-whose-answer-was-lost"),
        pytest.param("lost", "undrop", {}, None, id="19-a-table-undrop-whose-answer-was-lost"),
        pytest.param("lost", "namespace-undrop", {}, None, id="20-a-namespace-undrop-whose-answer-was-lost"),
        pytest.param("lost", "register", {}, {}, id="21-a-register-whose-answer-was-lost"),
        pytest.param("died-before-the-revoke", "deregister", {}, {}, id="22-a-deregister-lost-after-its-detach"),
        pytest.param("lost", "create", {}, None, id="23-a-create-whose-answer-was-lost"),
        pytest.param("lost", "unidentified-deregister", {}, {}, id="24-a-deregister-of-a-table-no-uuid-identifies-whose-answer-was-lost"),
    ],
)
def test_a_keyed_resend_is_answered_as_its_door_declares_its_takeover(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    door: str,
    query: dict[str, str],
    body: dict[str, Any] | None,
) -> None:
    """XC-219. A keyed drop or rename that landed leaves its name holding nothing, so its resend is authorized against the
    object the key was first claimed on: answered with the first answer, or, for a recoverable drop whose answer was lost,
    with the answer the mark on its table's row proves. Anyone else, or the caller once the rung no longer admits
    them, is refused exactly as on any missing name, and so is the key on another door, name or request, or one whose
    first request was refused. A deregister took the table's grants, so no rung can be asked of it: its resend under the
    key is answered the first answer, which the key's row holds. A
    takeover the evidence does not prove runs again against the state it finds (a drop another request landed first
    refuses 404; a create lost before it changed anything creates), and is refused as of unknown outcome where a second run would
    apply again (a restore). A drop lost after its mark and before its detach is answered as done: the mark is the drop,
    which the catalog completes; so is each judged door whose answer was lost after its change, by what its change left:
    a namespace create by its name naming the namespace it made, a rename by the new name naming the table, a table or
    namespace undrop by its name naming what it restored, a register by its name naming the table it registered, a
    deregister by the table being registered under no name (one no uuid identifies, by its name leading to its location
    no more), and a create by its name naming the table, written."""
    from catalog.api import idempotency as keyed_doors
    from catalog.api.authz import object_grants
    from catalog.api.dependencies import request_settings
    from catalog.core import native
    from catalog.core.config import get_settings
    from catalog.services import trashing
    from catalog.services.tables import creation
    from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE

    catalog = governed_catalog
    # A purging first drop runs where no recovery window is kept, which skipping asks the warehouse owner's verb for.
    settings = get_settings().model_copy(update={"trash_grace_days": 0.0 if query.get("purge") else 1.0})
    catalog.client.app.dependency_overrides[request_settings] = lambda: settings
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    alice = catalog.bearer("alice")
    arrow = {**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    assert catalog.client.post(f"{TABLE}/create", content=_rows(1), headers=arrow).status_code == 200
    assert catalog.client.post(f"{TABLE}/insert", params={"mode": "append"}, content=_rows(2), headers=arrow).status_code == 200
    uuid = catalog.client.post(f"{TABLE}/describe", json={}, headers=alice).json()["properties"][UUID_PROPERTY]
    table = {
        "create": "/v1/table/lance_catalog$db$fresh",
        "namespace-create": "/v1/namespace/lance_catalog$db$sub",
        "namespace-undrop": "/v1/namespace/lance_catalog$db$sub",
    }.get(door, TABLE)
    location = catalog.client.post(f"{TABLE}/describe", json={}, headers=alice).json()["location"]
    made: dict[str, str] = {}
    if door == "undrop":
        assert catalog.client.post(f"{TABLE}/drop", headers=alice).status_code == 200
    if door == "namespace-undrop":
        assert catalog.client.post(f"{table}/create", json={}, headers=alice).status_code == 200
        made.update(catalog.client.post(f"{table}/describe", json={}, headers=alice).json()["properties"])
        assert catalog.client.post(f"{table}/drop", json={"behavior": "Cascade"}, headers=alice).status_code == 200
        door = "undrop"
    if door == "unidentified-deregister":
        # A `__manifest` row at a location no table's row holds, the estate admin's to deregister ([[LH-534]]).
        connect("dir", {"root": get_settings().root}).register_table(RegisterTableRequest(id=["lance_catalog", "db", "lost"], location="held"))
        catalog.store.write((catalog.person("alice"), "owner", "estate:rask"))
        # The backend's deregister answers the location as a URL, which the catalog answers as it is.
        table, door, location = "/v1/table/lance_catalog$db$lost", "deregister", Path(get_settings().root, "held").as_uri()
    if door == "register":
        # A dataset written beside the catalog's own tables, since the uuid directories under the root are the catalog's.
        lance.write_dataset(
            pa.table({"id": [1]}), f"{location.removeprefix('file://').rsplit('/', 1)[0]}/held", data_storage_version="2.2", enable_stable_row_ids=True
        )
        table, body = "/v1/table/lance_catalog$db$held", {"location": "held"}

    async def lost(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the pod ended before the answer was recorded")

    def faults(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the pod ended before the door changed anything")

    detach = native.call

    def detach_faults(ns: LanceNamespace, op: str, request: object) -> object:
        if op == "deregister_table":
            raise RuntimeError("the pod ended after the table was marked dropped, before the detach")
        return detach(ns, op, request)

    if case == "refused-first":
        protected = catalog.client.post("/management/v1/table/lance_catalog$db$t/protection", json={"protected": True}, headers=alice)
        assert protected.status_code == 200, protected.text
    with monkeypatch.context() as during:
        if case == "lost":
            during.setattr(keyed_doors.Converge, "remember", lost)
        if case == "retired-by-another":
            during.setattr(trashing, "mark_dropped", lost)
        if case == "died-before-the-change":
            during.setattr(creation, "create_table", faults)
        if case == "died-before-the-detach":
            during.setattr(native, "call", detach_faults)
        if case == "died-before-the-revoke":
            during.setattr(object_grants, "revoke_ownership", lost)
        try:
            first = _keyed(catalog, "alice", FIRST_KEY, door, query, body, table=table)
        except RuntimeError:
            first = None
    if case == "refused-first":
        assert first is not None and first.status_code == 409, first.text if first is not None else None
        assert catalog.client.post(f"{TABLE}/drop", params={"force": "true"}, headers=alice).status_code == 200
    if case == "retired-by-another":
        assert catalog.client.post(f"{TABLE}/drop", headers=alice).status_code == 200
    if case == "revoked":
        catalog.store.delete(*[held for held in catalog.store.tuples() if held[0] == catalog.person("alice")])
    who, key = {"no-record": ("alice", "0b6f3f0e-5c7a-4a43-9d6e-2f1c8a9b7e12"), "another-caller": ("bob", FIRST_KEY)}.get(case, ("alice", FIRST_KEY))
    # The resend's door, query and name, where it is not the first request's.
    door, query, body, table = {
        "another-door": ("deregister", {}, None, table),
        "another-request": ("drop", {"purge": "true"}, None, table),
        "another-name": ("drop", {}, None, "/v1/table/lance_catalog$db$other"),
    }.get(case, (door, query, body, table))

    again = _keyed(catalog, who, key, door, query, body, table=table)

    if case == "died-before-the-detach":
        assert first is None, "the first drop must have died at its detach"
        assert _seen(again) == (200, {"transaction_id": f"lance_catalog$db$t${uuid}"}), f"a marked drop is the drop: {again.text}"
    elif door == "namespace-create":
        made = catalog.client.post(f"{table}/describe", json={}, headers=alice).json()["properties"]
        assert (again.status_code, again.json()) == (200, {"properties": made}), f"a namespace the first create made is the create: {again.text}"
    elif case == "answered" or (case == "lost" and door == "drop"):
        answered = {"transaction_id": f"lance_catalog$db$t${uuid}"} if first is None else first.json()
        assert _seen(again) == (200, answered), again.text
    elif case == "retired-by-another":
        assert (again.status_code, again.json().get("code")) == (404, 4), again.text
    elif case == "died-before-the-change":
        assert first is None, "the first create must have died"
        assert again.status_code == 200, again.text
        assert catalog.client.post(f"{table}/describe", json={}, headers=alice).status_code == 200, "the resend must have created the table"
    elif case in ("lost", "died-before-the-revoke") and door != "restore":
        assert first is None, f"the first attempt must have ended unanswered: {first.text if first is not None else None}"
        answered = {
            "rename": lambda: {},
            "undrop": lambda: {"properties": made} if table.startswith("/v1/namespace") else {"location": uuid},
            "register": lambda: {"location": "held"},
            "deregister": lambda: {"id": table.rsplit("/", 1)[-1].split("$"), "location": location},
            # The create answers its location under the root as the catalog is configured with it; describe answers a URL.
            "create": lambda: {
                "location": catalog.client.post(f"{table}/describe", json={}, headers=alice).json()["location"].removeprefix("file://"),
                "version": 1,
            },
        }[door]
        assert (again.status_code, again.json()) == (200, answered()), f"what the first attempt's change left is its answer: {again.text}"
    elif case == "lost":
        assert (again.status_code, again.json().get("code")) == (409, 14), again.text
        twice = _keyed(catalog, who, key, door, query, body, table=table)
        assert (twice.status_code, twice.json().get("code")) == (409, 14), f"a refusal of unknown outcome gives no claim back: {twice.text}"
    else:
        assert _seen(again) == _seen(_keyed(catalog, who, None, door, query, body, table=table)), "the refusal must be the one any missing name gets"
        assert again.status_code == 403, again.text


class TestARequestIsDigestedWithoutACopy:
    def test_digesting_a_body_allocates_no_block_of_its_size(self) -> None:
        """XC-219. A keyed request's body, up to the body cap, is digested where it lies: a second copy of it would double
        the memory a maximum-size write holds."""
        from catalog.api.idempotency import request_digest

        body = os.urandom(8 << 20)
        tracemalloc.start()
        try:
            request_digest(body, query=[("mode", "append")], headers={})
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 1 << 20, f"digesting an 8 MiB body peaked at {peak} bytes"


def test_the_expiry_timer_deletes_the_keys_past_their_lifetime_and_none_an_attempt_holds(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
) -> None:
    """[[LH-576]] A key answers its resends for its lifetime; past it the catalog's expiry timer deletes its row, so a resend
    runs as a new request. A row whose lifetime ran out while an attempt still holds its lease is kept, and one whose lease
    ran out too goes."""
    from catalog.api import idempotency_expiry
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings
    from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
    from tests.app_state import app_of

    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    keyed = {**catalog.bearer("alice"), "Content-Type": ARROW_STREAM_MEDIA_TYPE, "Idempotency-Key": FIRST_KEY}
    assert catalog.client.post(f"{TABLE}/create", content=_rows(1), headers=keyed).status_code == 200
    held, lapsed, fresh = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(catalog_database.url, autocommit=True) as owner:
        for key, held_for, lives_for in ((held, "1 hour", "-1 second"), (lapsed, "-1 second", "-1 second"), (fresh, "1 hour", "1 day")):
            owner.execute(
                "INSERT INTO rask.idempotency_keys (scope, key, endpoint, target, digest, state, attempt, held_until, expires_at)"
                " VALUES ('acme', %s, 'POST /v1/table/{id}/create', 'db$t', %s, 'in_progress', 'a',"
                " clock_timestamp() + %s::interval, clock_timestamp() + %s::interval)",
                (key, DIGEST, held_for, lives_for),
            )
        owner.execute("UPDATE rask.idempotency_keys SET expires_at = clock_timestamp() - interval '1 second' WHERE key = %s", (uuid.UUID(FIRST_KEY),))

    ticked = catalog.client.portal.call(idempotency_expiry.tick, Tick(app_of(catalog.client), get_settings()))

    with psycopg.connect(catalog_database.url, autocommit=True) as owner:
        kept = {key for (key,) in owner.execute("SELECT key FROM rask.idempotency_keys").fetchall()}
    assert (ticked.expired, kept) == (2, {held, fresh})
    resent = catalog.client.post(f"{TABLE}/create", content=_rows(1), headers=keyed)
    assert (resent.status_code, resent.json().get("code")) == (409, 5), "a resend past the key's lifetime runs as a new request"


def test_a_renewal_that_fails_is_tried_again_and_never_fails_the_door_it_guards(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[[LH-576]] A renewal can fail with an error the database seam does not translate (a login refused before the server
    answers). It is tried again at the next turn, and the door it guards answers as it would have."""
    import time

    from catalog.services.tables import writes
    from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE

    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    arrow = {**catalog.bearer("alice"), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    assert catalog.client.post(f"{TABLE}/create", content=_rows(1), headers=arrow).status_code == 200
    renewals: list[str] = []

    async def refused(*_args: object, **_kwargs: object) -> bool:
        renewals.append("refused")
        raise OSError("the database refused the login")

    insert = writes.insert_into_table

    def slow_insert(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the door's own insert, passed through
        time.sleep(0.2)
        return insert(*args, **kwargs)

    monkeypatch.setattr(idempotency_records, "RENEW_SECONDS", 0.01)
    monkeypatch.setattr(idempotency_records, "renew", refused)
    monkeypatch.setattr(writes, "insert_into_table", slow_insert)

    answered = catalog.client.post(f"{TABLE}/insert", params={"mode": "append"}, content=_rows(2), headers={**arrow, "Idempotency-Key": FIRST_KEY})

    assert (answered.status_code, answered.json().get("num_inserted_rows")) == (200, 1), answered.text
    assert len(renewals) > 1, "a renewal that failed must be tried again at the next turn"
