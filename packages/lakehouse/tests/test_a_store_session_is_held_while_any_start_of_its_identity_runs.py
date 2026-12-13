"""A service's object-store session is held for as long as any start of its identity runs in the process, and no longer.

A pod projects one token, so its process holds one session per identity (`lakehouse.storage.store_session.SESSIONS`), and
every signer in it reads that session through the process's settings. Two starts of one identity in one process (two apps
a test builds, a lifespan entered again) keep the same session renewed, so one start's stop leaves it to the other, even
to one still exchanging its token at boot, and the last start's stop drops it. An exchange still in flight when its start
is cancelled holds nothing once it answers, so no signer is handed a session no start renews. The token is exchanged at
a moto server's STS, which answers the web-identity exchange unsigned, as AWS does.
"""

import asyncio
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from lakehouse.process.supervision import Supervisor
from lakehouse.storage import store_session
from lakehouse.storage.credential import S3KeyPair, StoreCredentialUnavailableError
from lakehouse.storage.store_session import IssuedSession, SessionCache, StoreSession, WebIdentity, held_session


#: How long the test waits for an exchange to begin, and an exchange for the test to let it answer.
_WAIT_SECONDS = 30


@pytest.fixture
def identity(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebIdentity:
    """A service's identity at the store, its token exchanged at the moto server's STS, in a session cache of the test's own."""
    monkeypatch.setattr(store_session, "SESSIONS", SessionCache())
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    return WebIdentity(token_file=token, endpoint=moto_url, region="us-east-1", role_arn="arn:aws:iam::123456789012:role/rask")


def _hold_back_every_exchange(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """Hold each exchange from now on until the second event is set; the first is set once one has begun."""
    exchanging, answered = threading.Event(), threading.Event()
    exchange = store_session.exchange

    def _held_back(*args: Any, **kwargs: Any) -> IssuedSession:
        exchanging.set()
        answered.wait(timeout=_WAIT_SECONDS)
        return exchange(*args, **kwargs)

    monkeypatch.setattr(store_session, "exchange", _held_back)
    return exchanging, answered


def _signs_with(identity: WebIdentity) -> S3KeyPair | None:
    """What a signer of ``identity`` is handed now, or ``None`` where it is refused one."""
    try:
        return held_session(identity)
    except StoreCredentialUnavailableError:
        return None


@pytest.mark.asyncio
async def test_a_start_that_stops_leaves_the_session_to_another_start_of_its_identity(identity: WebIdentity, monkeypatch: pytest.MonkeyPatch) -> None:
    first = StoreSession(identity, session_name="first", duration_seconds=3600)
    second = StoreSession(identity, session_name="second", duration_seconds=3600)
    async with Supervisor() as first_loops, Supervisor() as second_loops:
        await first.start(first_loops)
        held = _signs_with(identity)
        assert held is not None, "the first start exchanged the token at boot"
        exchanging, answered = _hold_back_every_exchange(monkeypatch)
        starting = asyncio.create_task(second.start(second_loops))
        try:
            await asyncio.to_thread(exchanging.wait, _WAIT_SECONDS)
            await first.stop()
            while_the_second_exchanges = _signs_with(identity)
        finally:
            answered.set()
            await starting
        try:
            kept_by_the_second = _signs_with(identity)
        finally:
            await second.stop()
        after_the_last = _signs_with(identity)

    assert (while_the_second_exchanges, kept_by_the_second is not None, after_the_last) == (held, True, None)


@pytest.mark.asyncio
async def test_an_exchange_that_answers_after_its_start_was_cancelled_holds_no_session(identity: WebIdentity, monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = StoreSession(identity, session_name="cancelled", duration_seconds=3600)
    exchanging, answered = _hold_back_every_exchange(monkeypatch)
    async with Supervisor() as loops:
        starting = asyncio.create_task(cancelled.start(loops))
        try:
            await asyncio.to_thread(exchanging.wait, _WAIT_SECONDS)
            starting.cancel()
            with suppress(asyncio.CancelledError):
                await starting
        finally:
            answered.set()
    # Leaving the supervisor ends its threads, once the exchange in flight on one of them has answered.

    assert _signs_with(identity) is None


@pytest.mark.parametrize(
    ("refused", "held"),
    [
        pytest.param(store_session._BOOT_ATTEMPTS - 1, True, id="the-last-attempt-is-answered"),
        pytest.param(store_session._BOOT_ATTEMPTS, False, id="every-attempt-is-refused"),
    ],
)
def test_a_boot_exchange_waits_out_a_store_still_provisioning_up_to_its_bound(
    identity: WebIdentity, monkeypatch: pytest.MonkeyPatch, refused: int, held: bool
) -> None:
    """The store refuses the token until the provisioning hook has written its policy: the boot asks again, up to its
    bound of attempts, and fails closed past it, holding no session."""
    monkeypatch.setattr(store_session, "_BOOT_DELAY_SECONDS", 0.0)
    exchange, asked = store_session.exchange, []

    def refused_until_provisioned(*args: Any, **kwargs: Any) -> IssuedSession:
        asked.append(len(asked) + 1)
        if len(asked) <= refused:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no policy names this subject yet"}}, "AssumeRoleWithWebIdentity")
        return exchange(*args, **kwargs)

    monkeypatch.setattr(store_session, "exchange", refused_until_provisioned)
    booting = StoreSession(identity, session_name="boot", duration_seconds=3600)
    # As its start does, before it exchanges: a session is held only for an identity a start keeps.
    store_session.SESSIONS.keep(identity)
    try:
        booting.exchange_at_boot()
        failed = None
    except RuntimeError as exc:
        failed = exc

    assert (len(asked), store_session.SESSIONS.peek(identity) is not None, failed is None) == (refused + int(held), held, held)
