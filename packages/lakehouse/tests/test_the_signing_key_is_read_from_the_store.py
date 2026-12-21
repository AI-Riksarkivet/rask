"""A signer holds its own key only while its identity lists it, and heals in place ([[LH-064]]).

A verifier refuses an event signed with a key its identity does not publish and acknowledges the refusal, so a signer
that kept signing with an unlisted key would destroy every event it emits while every probe stayed green. The holder
therefore reads the seed and the published list under its own login to the store, is ready only while the derived key is listed,
holds no key at all once the store answers otherwise, rides through a store that does not answer on the key it holds for
as long as its login's lease stands, and keeps re-resolving so a store that is re-minted or seeded late is followed
without a restart.

DRIVEN AGAINST THE STORE'S HTTP API, which respx answers over the real `SecretStore` session: the claim is what the holder does
with each answer the store can give (a value, a 500, an empty field), so the answers are the inputs.
The holder's key constructor and list parser are plain stand-ins here, so each answer is the only input; the services'
suites build the holder with the real two (`services/maintenance/tests/test_the_sweep_signs_what_it_emits.py`).
"""

import asyncio
import time
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError, attach_signing, make_signing_holder, signing_ready_check
from lakehouse.process.lifecycle import mark_started
from lakehouse.process.probes import make_probes_router
from lakehouse.process.supervision import EndProcess, Supervisor
from tests.secret_store_double import SecretStoreDouble


IDENTITY = "service-test"


class _Key(BaseModel):
    """What the holder needs of a key: the text a verifier lists and the id that names it."""

    model_config = ConfigDict(frozen=True)

    public_nkey: str
    kid: str


def _load_key(seed: str) -> _Key:
    if not seed.startswith("SEED-"):
        raise ValueError("not a seed")
    name = seed.removeprefix("SEED-")
    return _Key(public_nkey=f"PUB-{name}", kid=name)


def _parse_published(field: str) -> list[str]:
    return [entry.strip() for entry in field.split(",") if entry.strip()]


def _holder(secrets: SecretStore, *, refresh_seconds: float = 300.0, retry_seconds: float = 15.0) -> SigningKeyHolder[_Key]:
    return SigningKeyHolder(
        secrets=secrets,
        identity=IDENTITY,
        load_key=_load_key,
        parse_published=_parse_published,
        refresh_seconds=refresh_seconds,
        retry_seconds=retry_seconds,
    )


def _found(field: str, value: str) -> httpx.Response:
    """The store's answer to a read of a secret holding ``field``."""
    return SecretStoreDouble.held({field: value})


class _Store:
    """The store's two answers for this identity, changeable between reads, and the process's session with it."""

    def __init__(self, double: SecretStoreDouble, session: SecretStore) -> None:
        self.seed = double.hold(f"signing-key-{IDENTITY}", httpx.Response(500))
        self.keys = double.hold(f"signing-public-{IDENTITY}", httpx.Response(500))
        self.session = session

    def serve(self, seed: httpx.Response, keys: httpx.Response) -> None:
        self.seed.mock(return_value=seed)
        self.keys.mock(return_value=keys)


@pytest.fixture
def store(secret_store: SecretStoreDouble, secret_session: SecretStore, respx_allows_unused_routes: None) -> _Store:
    """The store holding both of the identity's secrets, and the process's session with it. A signer that cannot use its
    seed never asks for its key list, so one of the two may go unread."""
    return _Store(secret_store, secret_session)


def _held_kid(holder: SigningKeyHolder[_Key]) -> str | None:
    try:
        return holder.key().kid
    except SigningKeyUnavailableError:
        return None


async def _reaches(holder: SigningKeyHolder[_Key], kid: str | None, state: str) -> None:
    deadline = time.monotonic() + 5.0
    while _held_kid(holder) != kid:
        assert time.monotonic() < deadline, f"the signer never reached {state}: it holds {_held_kid(holder)!r}, wanted {kid!r}"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("seed", "keys", "kid"),
    [
        pytest.param(httpx.Response(500), _found("keys", "PUB-a"), None, id="a-seed-the-store-cannot-answer"),
        pytest.param(_found("seed", ""), _found("keys", "PUB-a"), None, id="an-empty-seed"),
        pytest.param(_found("seed", "not-a-seed"), _found("keys", "PUB-a"), None, id="a-seed-that-is-no-key"),
    ],
)
def test_a_signer_holds_a_key_only_while_its_identity_lists_it(store: _Store, seed: httpx.Response, keys: httpx.Response, kid: str | None) -> None:
    store.serve(seed, keys)
    holder = _holder(store.session)

    ready = holder.resolve()

    assert (ready, holder.ready, _held_kid(holder)) == (kid is not None, kid is not None, kid)
    # One attempt a pass: a signer that cannot read its seed is asked again by its loop, never held by a boot's budget.
    assert store.seed.call_count == 1


@pytest.mark.parametrize(
    ("store_named", "identity"),
    [pytest.param(False, IDENTITY, id="an-identity-and-no-secret-store"), pytest.param(True, "", id="a-secret-store-and-no-identity")],
)
def test_a_service_with_no_secret_store_or_no_identity_signs_nothing(request: pytest.FixtureRequest, store_named: bool, identity: str) -> None:
    """A stack with no store has no key to read, and a service with no identity no name to publish under: neither builds a
    holder, so each emits what it emits unsigned."""
    secrets = request.getfixturevalue("store").session if store_named else None

    assert make_signing_holder(secrets=secrets, identity=identity, load_key=_load_key, parse_published=_parse_published) is None


@pytest.mark.parametrize(
    ("then", "admitted", "kid"),
    [
        pytest.param(httpx.Response(503), True, "a", id="a-store-that-answers-nothing-of-the-key"),
        pytest.param(httpx.Response(429), True, "a", id="a-store-that-asks-it-to-come-back"),
        pytest.param(httpx.ConnectError("the store is away"), True, "a", id="a-store-that-cannot-be-reached"),
        pytest.param(SecretStoreDouble.refused(404, "no secret at this path"), True, None, id="a-store-that-says-the-key-is-gone"),
        pytest.param(SecretStoreDouble.refused(403), True, None, id="a-store-that-no-longer-lets-it-read-the-key"),
        pytest.param(httpx.Response(503), False, None, id="no-answer-once-the-login-it-was-admitted-under-has-run-out"),
    ],
)
def test_a_signer_keeps_the_key_it_holds_through_an_outage_and_drops_it_on_the_stores_own_no(
    store: _Store, monkeypatch: pytest.MonkeyPatch, then: httpx.Response | Exception, admitted: bool, kid: str | None
) -> None:
    """An outage says nothing of the key, so a service rides through it on the key it holds; a refusal is the store
    answering that the key is not this signer's to read any more, and it stops signing. The ride lasts as long as the
    login the store last admitted the process under: a store that refuses its next login is heard by the session's
    loop and by no read, so past that lease nothing says the process may still read its key."""
    store.serve(_found("seed", "SEED-a"), _found("keys", "PUB-a"))
    holder = _holder(store.session)
    assert holder.resolve()
    if not admitted:
        monkeypatch.setattr(store.session, "holds_login", lambda: False)
    if isinstance(then, Exception):
        store.seed.mock(side_effect=then)
    else:
        store.seed.mock(return_value=then)

    ready = holder.resolve()

    assert (ready, holder.ready, _held_kid(holder)) == (kid is not None, kid is not None, kid)


@pytest.mark.asyncio
async def test_a_signer_heals_in_place_follows_a_re_minted_store_and_drops_an_unlisted_key(store: _Store) -> None:
    """Driven through the background loop, with a poll for each state it must reach: the loop is the claim."""

    store.serve(httpx.Response(500), _found("keys", "PUB-a"))
    holder = _holder(store.session, refresh_seconds=0.05, retry_seconds=0.01)

    async with Supervisor() as loops:
        await holder.start(loops)
        try:
            assert _held_kid(holder) is None, "the signer held a key the store would not give it"

            store.serve(_found("seed", "SEED-a"), _found("keys", "PUB-a"))
            await _reaches(holder, "a", "the key the store later answered")

            store.serve(_found("seed", "SEED-b"), _found("keys", "PUB-b"))
            await _reaches(holder, "b", "the key a re-minted store published")

            store.serve(_found("seed", "SEED-b"), _found("keys", "PUB-c"))
            await _reaches(holder, None, "no key once its identity stopped listing it")
        finally:
            await holder.stop()


@pytest.mark.asyncio
async def test_a_signer_whose_refresh_pass_faults_resolves_its_key_on_the_next_pass(store: _Store, caplog: pytest.LogCaptureFixture) -> None:
    """A pass that raises what no store answer accounts for is logged and the loop goes on, because the next pass is the
    only way a signer heals: a loop that ended on one fault would leave the signer unready until a restart. The fault is
    raised by the transport under the real session, so it passes the session's and the holder's own handling of the
    store's answers and reaches the loop; the supervisor records an ended loop instead of ending the test's process."""
    store.serve(httpx.Response(500), _found("keys", "PUB-a"))
    holder = _holder(store.session, refresh_seconds=0.05, retry_seconds=0.01)
    ended: list[str] = []
    seed_reads = 0

    def seed_answer(_request: httpx.Request) -> httpx.Response:
        nonlocal seed_reads
        seed_reads += 1
        if seed_reads == 1:
            raise RuntimeError("a fault no answer of the store accounts for")
        return _found("seed", "SEED-a")

    async with Supervisor(end=cast(EndProcess, lambda event, **_: ended.append(event))) as loops:
        await holder.start(loops)
        try:
            assert _held_kid(holder) is None, "the signer held a key the store would not give it"
            store.seed.mock(side_effect=seed_answer)

            await _reaches(holder, "a", "the key the pass after a failed one read")
        finally:
            await holder.stop()

    failed = [record for record in caplog.records if record.getMessage() == "signing_key_pass_failed"]
    assert (len(failed), ended) == (1, [])


@pytest.mark.parametrize(
    ("seed", "wired", "readiness"),
    [
        pytest.param(_found("seed", "SEED-a"), True, (200, "ready"), id="a-key-its-identity-lists"),
        pytest.param(httpx.Response(500), True, (503, "unhealthy"), id="no-key"),
        pytest.param(None, True, (200, "ready"), id="signing-off-by-setting"),
        pytest.param(None, False, (503, "unhealthy"), id="no-holder-ever-published"),
    ],
)
def test_a_signer_reports_ready_only_while_it_holds_its_key(
    store: _Store, caplog: pytest.LogCaptureFixture, seed: httpx.Response | None, wired: bool, readiness: tuple[int, str]
) -> None:
    """A process whose lifespan never published a holder cannot say whether it could sign, so it is out of rotation and
    says why once, however often it is probed; one that published ``None`` signs nothing by setting and is ready."""
    holder: SigningKeyHolder[_Key] | None = None
    if seed is not None:
        store.serve(seed, _found("keys", "PUB-a"))
        holder = _holder(store.session)
        holder.resolve()
    app = FastAPI()
    app.include_router(make_probes_router(signing_ready_check()))
    mark_started(app)
    if wired:
        attach_signing(app, holder)
    client = TestClient(app)

    answers = {(answer.status_code, answer.json()["status"]) for answer in (client.get("/readyz") for _ in range(3))}
    signing = client.get("/readyz").json().get("components", {}).get("signing")
    missing = [getattr(record, "wire", None) for record in caplog.records if record.levelname == "ERROR" and record.getMessage() == "missing_wire"]

    assert answers == {readiness}
    if not wired:
        assert (signing, missing) == ("the lifespan published no signing holder, not even signing off", ["signing"])


@pytest.mark.parametrize(
    ("identity", "refresh_seconds", "retry_seconds"),
    [
        pytest.param("../lance", 300.0, 15.0, id="an-identity-that-escapes-its-secret-name"),
        pytest.param("Service-Test", 300.0, 15.0, id="an-identity-the-chart-never-renders"),
        pytest.param(IDENTITY, 301.0, 15.0, id="a-refresh-longer-than-five-minutes"),
        pytest.param(IDENTITY, 10.0, 15.0, id="a-retry-slower-than-the-refresh"),
    ],
)
def test_a_holder_refuses_an_identity_and_intervals_it_could_not_honour(store: _Store, identity: str, refresh_seconds: float, retry_seconds: float) -> None:
    with pytest.raises(ValueError, match=r"signing identity|intervals"):
        SigningKeyHolder(
            secrets=store.session,
            identity=identity,
            load_key=_load_key,
            parse_published=_parse_published,
            refresh_seconds=refresh_seconds,
            retry_seconds=retry_seconds,
        )
