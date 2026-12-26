"""How every OpenFGA call retries a transient failure and then fails closed, with each client's circuit and list deadline.

Every call goes through `guarded`. When its retries run out it raises `ServiceUnavailableError` (503): an outage is
never answered as an allow or a deny. The SDK's own retries are off (`fga_provision.make_client`).
"""

import asyncio
import logging
import time
import weakref
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Final

import aiohttp
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models.check_error import CheckError
from pydantic import BaseModel, ConfigDict, Field
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from lakehouse.governed.machine_identity import IdentityTokenUnavailableError


log = logging.getLogger(__name__)


class RetryPolicy(BaseModel):
    """How one OpenFGA call retries a transient failure before it fails closed."""

    model_config = ConfigDict(frozen=True)

    #: Tries in all, the first included.
    attempts: int = Field(default=3, ge=1)
    #: The first wait between two tries, which doubles (with jitter) up to `max_backoff_seconds`.
    backoff_seconds: float = Field(default=0.2, ge=0)
    max_backoff_seconds: float = Field(default=2.0, ge=0)
    #: How long one call's tries may take together. No further try starts past it.
    overall_budget_seconds: float = Field(default=15.0, gt=0)


DEFAULT_RETRY: Final = RetryPolicy()
#: One try and no wait, for a read on a path with a deadline of its own.
ONE_ATTEMPT: Final = RetryPolicy(attempts=1)

#: Calls in a row that end in an outage, each after its retries, before the circuit opens.
BREAKER_THRESHOLD: Final = 5
#: Seconds an open circuit refuses every call before it lets calls through to ask again.
BREAKER_RESET_SECONDS = 15.0

# The SDK raises an unreachable server as aiohttp's or the socket's own error, never as its `ApiException`. A token file
# that cannot be read is the same kind: nothing was sent, and the next read may find the file the kubelet wrote.
_TRANSIENT_NETWORK: tuple[type[BaseException], ...] = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    OSError,
    IdentityTokenUnavailableError,
)


class UnansweredBatchItemsError(Exception):
    """BatchCheck answered, but not for every item: each one named here carries its own `CheckError`.

    The SDK reports such an item as `allowed=False`, so the verdict alone would turn an OpenFGA fault into a denial. It is
    transient only when no item names an `input_error`, which every further try would meet again.
    """

    def __init__(self, unanswered: dict[str, CheckError]) -> None:
        self.transient = not any(error.input_error for error in unanswered.values())
        named = ", ".join(f"{obj} ({error.input_error or error.internal_error}: {error.message})" for obj, error in sorted(unanswered.items()))
        super().__init__(f"OpenFGA could not answer {len(unanswered)} batch item(s): {named}")


#: Every exception an OpenFGA call fails closed on (503).
FAIL_CLOSED: Final[tuple[type[BaseException], ...]] = (ApiException, UnansweredBatchItemsError, *_TRANSIENT_NETWORK)


def _is_transient(exc: BaseException) -> bool:
    """Whether a retry may clear `exc`: a transport error, OpenFGA's 429 or 5xx, or a batch only the server failed."""
    if isinstance(exc, _TRANSIENT_NETWORK):
        return True
    if isinstance(exc, UnansweredBatchItemsError):
        return exc.transient
    if not isinstance(exc, ApiException):
        return False
    if exc.status in (0, None):
        return True  # the SDK failed before it had an answer
    return bool(exc.is_retryable())


def _is_worth_sending_again(exc: BaseException) -> bool:
    """Whether a call that failed with `exc` is sent again: a transient failure, or a Write OpenFGA rolled back.

    On a SQL datastore, a Write that meets another transaction inserting the same tuple is rolled back whole and answered
    409. It committed nothing, and the Writes sent through here end in the same state however often they land. A conflict
    is no outage and never counts toward the circuit.
    """
    return _is_transient(exc) or (isinstance(exc, ApiException) and bool(exc.status == HTTPStatus.CONFLICT))


class _Circuit:
    """One OpenFGA client's circuit, which every call `guarded` makes through that client passes.

    Closed, it counts outages in a row, and at `BREAKER_THRESHOLD` it opens and refuses every call for
    `BREAKER_RESET_SECONDS`. Then calls pass again, and the first to end decides: an answer closes the circuit, an outage
    opens it at once. A call that is cancelled, or fails for a reason of this process's own, changes nothing.
    """

    def __init__(self) -> None:
        self._outages = 0
        self._opened_at: float | None = None

    def refuses(self) -> bool:
        """Whether a call made now is refused without dialling."""
        return self._opened_at is not None and time.monotonic() - self._opened_at < BREAKER_RESET_SECONDS

    def answered(self) -> None:
        """OpenFGA answered, with a verdict or a definitive refusal of the request."""
        self._outages = 0
        self._opened_at = None

    def outage(self) -> None:
        """A call ended in an outage after its retries."""
        self._outages += 1
        if self._opened_at is not None or self._outages >= BREAKER_THRESHOLD:
            self._opened_at = time.monotonic()


#: Each client's circuit. The keys are weak, so a closed client's circuit goes with it.
_CIRCUITS: Final[weakref.WeakKeyDictionary[OpenFgaClient, _Circuit]] = weakref.WeakKeyDictionary()


def _circuit_of(client: OpenFgaClient) -> _Circuit:
    return _CIRCUITS.setdefault(client, _Circuit())


#: OpenFGA's own default for `listObjectsDeadline` and `listUsersDeadline`.
DEFAULT_LIST_DEADLINE_SECONDS: Final = 3.0

#: The deadline OpenFGA runs each client's listings with. The keys are weak, so a closed client's goes with it.
_LIST_DEADLINES: Final[weakref.WeakKeyDictionary[OpenFgaClient, float]] = weakref.WeakKeyDictionary()


def expect_list_deadline(client: OpenFgaClient, seconds: float) -> None:
    """Record the deadline, in seconds, that `client`'s OpenFGA runs its listings with."""
    _LIST_DEADLINES[client] = seconds


def list_deadline_of(client: OpenFgaClient) -> float:
    """The deadline, in seconds, that `client`'s OpenFGA runs its listings with. A listing that took as long may be cut."""
    return _LIST_DEADLINES.get(client, DEFAULT_LIST_DEADLINE_SECONDS)


def _log_retry(retry_state: RetryCallState) -> None:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    log.warning(
        "openfga_call_retry",
        extra={
            "attempt": retry_state.attempt_number,
            "exception_type": type(exc).__name__ if exc else None,
            "status": getattr(exc, "status", None),
        },
    )


def retrying[T](policy: RetryPolicy) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """A decorator that retries transient OpenFGA failures and rolled-back Writes, bounded by tries and by time."""
    return retry(
        retry=retry_if_exception(_is_worth_sending_again),
        stop=stop_after_attempt(policy.attempts) | stop_after_delay(policy.overall_budget_seconds),
        wait=wait_exponential_jitter(initial=policy.backoff_seconds, max=policy.max_backoff_seconds),
        before_sleep=_log_retry,
        reraise=True,
    )


async def guarded[T](
    client: OpenFgaClient,
    operation: Callable[[], Awaitable[T]],
    *,
    event: str,
    extra: dict[str, object] | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> T:
    """Run one OpenFGA operation: retry it, then fail closed.

    Args:
        client: The client `operation` calls OpenFGA through, whose circuit the call passes.
        operation: The call, made once per try.
        event: The log line's name when the call fails for good.
        extra: What was being asked, for that log line.
        retry: How a failure is retried.

    Raises:
        ServiceUnavailableError: The call failed for good, or the circuit is open and nothing was sent. The message is the
            same for every call, so a caller cannot tell which authorization question failed.
    """
    circuit = _circuit_of(client)
    if circuit.refuses():
        log.warning("openfga_circuit_open", extra=extra)
        raise ServiceUnavailableError("authorization service unavailable")
    try:
        answer = await retrying(retry)(operation)()
    except FAIL_CLOSED as exc:
        if _is_transient(exc):
            circuit.outage()
        else:
            circuit.answered()
        log.exception(event, extra=extra)
        raise ServiceUnavailableError("authorization service unavailable") from exc
    circuit.answered()
    return answer


__all__ = [
    "BREAKER_RESET_SECONDS",
    "BREAKER_THRESHOLD",
    "DEFAULT_LIST_DEADLINE_SECONDS",
    "DEFAULT_RETRY",
    "FAIL_CLOSED",
    "ONE_ATTEMPT",
    "RetryPolicy",
    "UnansweredBatchItemsError",
    "expect_list_deadline",
    "guarded",
    "list_deadline_of",
    "retrying",
]
