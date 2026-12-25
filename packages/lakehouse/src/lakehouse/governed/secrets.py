"""This process's session with the secret store (OpenBao): a login as the pod's own ServiceAccount, and reads under it.

A secret comes from the store alone, never from the environment or a volume, and the store token stays in memory. A service
opens one session with `secret_store_session`, whose loop keeps it logged in; a tool opens a `SecretStore` and closes it.

The store answers 403 both to a token it dropped and to a secret the role may not read. So a refused read is never a reason
to log in again: only the store's answer to the token's question about itself is.
"""

import asyncio
import logging
import re
import ssl
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self

import httpx
from opentelemetry.instrumentation.utils import suppress_instrumentation
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from tenacity import (
    Retrying,
    before_sleep_log,
    retry_if_exception_type,
    sleep_using_event,
    stop_after_attempt,
    stop_when_event_set,
    wait_exponential_jitter,
)

from lakehouse.governed.projected_token import read_token_file


if TYPE_CHECKING:
    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor

log = logging.getLogger(__name__)

#: The share of its lease after which the loop makes a login again. The rest is time to ask again in.
_RENEWED_AT: Final = 1 / 2

#: The share of its lease a login is used for. The rest is left for a read in flight and for clocks that differ.
_LEASE_USED: Final = 9 / 10

#: The longest lease a login is taken with. A role written with no `token_ttl` issues tokens of weeks, which would never
#: rotate, so such a login is refused and the start fails.
_LONGEST_LEASE_SECONDS: Final = 3600

#: The seconds between two passes of a service's loop.
_RENEWAL_WAKE_SECONDS: Final = 15.0

#: The shortest lease a login is taken with, the least in which the loop is sure of a pass that asks the store and one
#: that logs in again before the token is used up. The chart holds a role to the same (`lance.storeTokenSeconds`).
_SHORTEST_LEASE_SECONDS: Final = 60

#: How long after a loop's last pass a read still leaves logging in to it.
_LOOP_SILENT_SECONDS: Final = 4 * _RENEWAL_WAKE_SECONDS

#: Where the wait between logins the store refuses in a row stops doubling: at fifteen passes, four minutes.
_LONGEST_UNANSWERED_ROW: Final = 5

#: Where a token asks the store about itself. The role's policy must grant it.
_ASKS_ABOUT_ITSELF: Final = "auth/token/lookup-self"

#: Where a token ends itself and every lease issued under it. The policy of a role that runs one task must grant it.
_ENDS_ITSELF: Final = "auth/token/revoke-self"

#: One segment of a store path that a deployment names. It holds no `/` or `%`, so it cannot reach another path.
STORE_PATH_SEGMENT: Final = r"[a-z0-9][a-z0-9_.-]{0,252}"
_PATH_SEGMENT: Final = re.compile(STORE_PATH_SEGMENT)

#: The bound on the readiness report's one read of the store.
_ANSWER_SECONDS: Final = 2.0

#: The budget every call defaults to: about two minutes in all, which waits out a store still being seeded at start. A
#: caller on a request path passes one attempt.
_BOOT_ATTEMPT_SECONDS: Final = 5.0
_BOOT_ATTEMPTS: Final = 10
_BOOT_BACKOFF_SECONDS: Final = 3.0

#: The longest wait between two attempts.
_LONGEST_BACKOFF_SECONDS: Final = 15

#: A secret's name becomes a segment of the store's path, so it may hold nothing a URL would read.
_SECRET_NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,252}")

#: What an HTTP header carries as it stands: visible ASCII.
_HEADER_SAFE: Final = re.compile(r"[\x21-\x7e]+")


class SecretStoreSettings(BaseSettings):
    """Where this process's secret store is, and who the process logs in to it as."""

    # No `validate_by_name`: the environment source would then read each bare field name as a second variable.
    model_config = SettingsConfigDict(extra="ignore")

    #: The store's address. Empty for a process with no secret store, which reads no secret and signs nothing.
    address: str = Field(default="", alias="RASK_SECRET_STORE_ADDR")
    #: The Kubernetes auth role this process logs in as, which the store binds to the pod's own ServiceAccount.
    role: str = Field(default="", alias="RASK_SECRET_STORE_ROLE")
    #: The mount of the store's Kubernetes auth method.
    auth_mount: str = Field(default="kubernetes", alias="RASK_SECRET_STORE_AUTH_MOUNT")
    #: The KV v2 mount the secrets are under.
    kv_mount: str = Field(default="secret", alias="RASK_SECRET_STORE_KV_MOUNT")
    #: The projected ServiceAccount token a login presents, read at each login because the kubelet rotates it.
    token_file: Path | None = Field(default=None, alias="RASK_SECRET_STORE_TOKEN_FILE")
    #: The only CA the store's certificate is checked against. Unset, it is checked against the certifi bundle.
    ca_file: Path | None = Field(default=None, alias="RASK_SECRET_STORE_CA_FILE")

    @model_validator(mode="after")
    def _a_store_names_who_logs_in(self) -> Self:
        if self.address and not (self.role and self.token_file):
            raise ValueError(
                "RASK_SECRET_STORE_ADDR names a store this process logs in to as itself: set RASK_SECRET_STORE_ROLE to its role "
                "there and RASK_SECRET_STORE_TOKEN_FILE to its projected token"
            )
        return self


def fits_a_header(credential: str) -> bool:
    """Whether `credential` is visible ASCII, which an HTTP header carries as it stands.

    Ask before sending one: httpx (0.28.1) quotes a header value it refuses in its error, which would put the credential in
    the log.
    """
    return _HEADER_SAFE.fullmatch(credential) is not None


class _NotServedError(RuntimeError):
    """An attempt this module found unserved: no identity to present, an answer of the wrong shape, or no time left."""


class SecretStoreUnansweredError(ConnectionError):
    """The store gave no answer about a secret, so nothing is known of it.

    It could not be reached, ran out the caller's time, asked the caller to come back (408, 429) or answered a server
    error. Any other 4xx is an answer: the secret is not there, or not this process's to read.
    """


#: The 4xx answers that ask the caller to come back.
_COME_BACK: Final = frozenset({httpx.codes.REQUEST_TIMEOUT, httpx.codes.TOO_MANY_REQUESTS})


#: What an attempt the store did not serve raises. Anything else is a defect and propagates.
_NOT_SERVED: Final = (httpx.HTTPError, _NotServedError)


class _Login(BaseModel):
    """A login the store admitted; both times are on the session's clock."""

    model_config = ConfigDict(frozen=True)

    token: SecretStr
    #: When a service's loop makes the next login.
    renew_after: float
    #: When this process stops using this one.
    expires: float


class _Issued(BaseModel):
    client_token: SecretStr
    #: Whole seconds. A token that never expires states zero, and is refused with every other lease out of bounds.
    lease_duration: int = Field(ge=_SHORTEST_LEASE_SECONDS, le=_LONGEST_LEASE_SECONDS)

    @field_validator("client_token")
    @classmethod
    def _a_header_carries_it(cls, token: SecretStr) -> SecretStr:
        if not fits_a_header(token.get_secret_value()):
            raise ValueError("the token is not one an HTTP header carries as it stands")
        return token


class _LoginAnswer(BaseModel):
    auth: _Issued


class DatabaseLogin(BaseModel):
    """A credential the store's database engine issued this process: a login role of its own and its password."""

    model_config = ConfigDict(frozen=True)

    username: str = Field(min_length=1)
    password: SecretStr


class _IssueAnswer(BaseModel):
    lease_duration: int = Field(gt=0)
    data: DatabaseLogin


class _Versioned(BaseModel):
    data: dict[str, str]


class _ReadAnswer(BaseModel):
    data: _Versioned


class SecretStore:
    """One process's session with its secret store: a login held while its lease lasts, and reads under it.

    Every method that asks the store blocks, so an async caller runs it in a thread. They share three arguments: `timeout`,
    the seconds each wait of one attempt is bounded by (for another reader's login, its own login and its request); `retries`,
    how many attempts are made; and `backoff`, the first wait between two attempts in seconds. Every attempt the store did not
    serve is made again, a refusal included, because a store still being seeded refuses a role or a secret not written yet.
    """

    def __init__(self, settings: SecretStoreSettings, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Open a session that has not logged in yet.

        Args:
            settings: The store, the role and the mounts.
            clock: Monotonic seconds; a login's lease is measured on it.

        Raises:
            ValueError: `settings` names no store.
            OSError: The CA file `settings` names cannot be read.
            ssl.SSLError: That file holds no certificate.
        """
        if not settings.address or settings.token_file is None:
            raise ValueError("no secret store is configured: RASK_SECRET_STORE_ADDR is unset")
        self._settings = settings
        self._token_file = settings.token_file
        self._clock = clock
        # A login carries the pod's identity token, so no ambient proxy or CA variable may say where it goes
        # (`trust_env=False`), and no redirect is followed (httpx's default).
        self._client = httpx.Client(base_url=settings.address.rstrip("/"), verify=_trusted(settings.ca_file), trust_env=False)
        self._held: _Login | None = None
        self._guard = threading.Lock()
        #: Set when the session is closed: no attempt starts after it, and a wait between two attempts is woken.
        self._closed = threading.Event()
        #: When the loop last made a pass, on the session's clock.
        self._last_pass: float | None = None
        # The three below are the loop's alone.
        #: How many logins in a row the store has admitted and then refused, and how many passes to sit out before the next.
        self._unanswered = 0
        self._sitting_out = 0
        #: The events logged of the current outage.
        self._said: set[str] = set()

    def log_in(self, *, timeout: float = _BOOT_ATTEMPT_SECONDS, retries: int = _BOOT_ATTEMPTS, backoff: float = _BOOT_BACKOFF_SECONDS) -> None:
        """Log in, and hold the login once the store has also answered its token about itself.

        Raises:
            RuntimeError: The store gave this process no usable login within the budget: it did not admit it, answered with a
                token this process does not take, or refused that token the question about itself.
        """
        try:
            self._asking_again(retries, backoff)(self._log_in_once, timeout)
        except _NOT_SERVED as exc:
            raise RuntimeError(f"the secret store gave this process no usable login as its role {self._settings.role!r}: {exc}") from exc

    def keep_logged_in(self, *, timeout: float = _BOOT_ATTEMPT_SECONDS) -> bool:
        """One pass of a service's loop: log in again when half the lease is used, or when the store refuses the held token.

        A refused token was dropped (revoked, or the store was replaced), so the pass logs in at once. When the store refuses
        the new login too, each further one waits twice the passes the last did, so a store that admits logins and honours
        none is not flooded with them. A login that fails leaves the held one in use until its lease is nearly out.

        `timeout` bounds the question and the login separately.

        Returns:
            Whether the store was asked for a login and admitted it.
        """
        now = self._last_pass = self._clock()
        held = self._held
        deadline = time.monotonic() + timeout
        refused = False
        if held is not None and now < held.renew_after:
            try:
                refused = not self._honoured(held, deadline)
            except _NOT_SERVED as exc:
                # An unanswered pass counts as one sat out, so an outage does not lengthen the wait.
                self._sitting_out = max(self._sitting_out - 1, 0)
                self._say_once(logging.WARNING, "secret_store_token_not_checked", error=str(exc))
                return False
            if not refused:
                self._unanswered = self._sitting_out = 0
                self._said.clear()
                return False
            if self._unanswered:
                # The login made on the last refusal is refused too: no dropped token explains that.
                self._say_once(logging.ERROR, "secret_store_token_cannot_ask_about_itself", role=self._settings.role, grant=_ASKS_ABOUT_ITSELF)
                if self._sitting_out:
                    self._sitting_out -= 1
                    return False
            else:
                self._say_once(logging.WARNING, "secret_store_token_dropped", role=self._settings.role)
            deadline = time.monotonic() + timeout
        try:
            with self._one_login(deadline):
                if self._held is not held:
                    return False  # a reader replaced it while this pass waited
                self._held = self._log_in(deadline)
        except _NOT_SERVED as exc:
            self._report_not_renewed(held, exc)
            return False
        if refused or self._unanswered:
            # A login made because the lease was due counts too: only the store's answer ends the row.
            self._unanswered = min(self._unanswered + 1, _LONGEST_UNANSWERED_ROW)
            self._sitting_out = 2 ** (self._unanswered - 1) - 1
        return True

    def read(
        self, name: str, *, timeout: float = _BOOT_ATTEMPT_SECONDS, retries: int = _BOOT_ATTEMPTS, backoff: float = _BOOT_BACKOFF_SECONDS
    ) -> dict[str, str]:
        """The fields of secret `name`, or `{}`, logged, when the store did not serve it within the budget.

        Raises:
            ValueError: `name` is no secret name.
        """
        try:
            return self.read_answered(name, timeout=timeout, retries=retries, backoff=backoff)
        except SecretStoreUnansweredError:
            return {}

    def read_answered(
        self, name: str, *, timeout: float = _BOOT_ATTEMPT_SECONDS, retries: int = _BOOT_ATTEMPTS, backoff: float = _BOOT_BACKOFF_SECONDS
    ) -> dict[str, str]:
        """The fields of secret `name`, or `{}`, logged, only when the store itself refused it (a 4xx).

        For a caller that must tell a secret that is gone from a store that said nothing.

        Raises:
            SecretStoreUnansweredError: The store did not answer within the budget.
            ValueError: `name` is no secret name.
        """
        if _SECRET_NAME.fullmatch(name) is None:
            raise ValueError(f"{name!r} is no secret name: it becomes a segment of the store's path, so only [a-z0-9-] is read")
        try:
            return self._asking_again(retries, backoff)(self._read_once, name, timeout)
        except _NOT_SERVED as exc:
            log.warning("secret_store_read_failed", extra={"secret": name, "error": str(exc)})
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.is_client_error and exc.response.status_code not in _COME_BACK:
                return {}
            raise SecretStoreUnansweredError(f"the secret store did not answer the read of {name!r}: {exc}") from exc

    def issue_database_credential(
        self, *, mount: str, role: str, timeout: float = _BOOT_ATTEMPT_SECONDS, retries: int = _BOOT_ATTEMPTS, backoff: float = _BOOT_BACKOFF_SECONDS
    ) -> DatabaseLogin:
        """A new database credential, issued by the engine at `mount` as its role `role`.

        Each call creates a login role whose lease is tied to this session's login. End it with `revoke_own_login`.

        Raises:
            ValueError: `mount` or `role` does not match `STORE_PATH_SEGMENT`.
            RuntimeError: The store issued no usable credential within the budget.
        """
        for segment in (mount, role):
            if _PATH_SEGMENT.fullmatch(segment) is None:
                raise ValueError(f"{segment!r} is no store path segment: it becomes a segment of the store's path, so only {STORE_PATH_SEGMENT} is asked for")
        try:
            return self._asking_again(retries, backoff)(self._issue_once, mount, role, timeout)
        except _NOT_SERVED as exc:
            raise RuntimeError(f"the secret store issued this process no database credential as {role!r} at {mount!r}: {exc}") from exc

    def revoke_own_login(self, *, timeout: float = _BOOT_ATTEMPT_SECONDS, retries: int = _BOOT_ATTEMPTS, backoff: float = _BOOT_BACKOFF_SECONDS) -> None:
        """End the login this process holds, and with it every lease issued under it, a database credential's included.

        A failure is logged, never raised: the login then lives out its lease. A refusal is asked again too, since a release's
        task can finish before the store has applied the policy that lets the token end itself.
        """
        try:
            ended = self._asking_again(retries, backoff)(self._revoke_once, timeout)
        except _NOT_SERVED as exc:
            log.warning("secret_store_login_not_ended", extra={"role": self._settings.role, "error": str(exc)})
            return
        if ended:
            log.info("secret_store_login_ended", extra={"role": self._settings.role})

    def _revoke_once(self, timeout: float) -> bool:
        """One attempt to end the held login; whether there was one to end."""
        deadline = time.monotonic() + timeout
        with self._one_login(deadline):
            held = self._held
            if held is None:
                return False
            answer = self._client.post(f"/v1/{_ENDS_ITSELF}", headers=_under(held), timeout=self._left(deadline))
            answer.raise_for_status()
            self._held = None
            return True

    def holds_login(self) -> bool:
        """Whether this process holds a login whose lease has not run out.

        A caller that goes on using a secret it read before, while the store does not answer, does so only while this holds.
        """
        held = self._held
        return held is not None and self._clock() < held.expires

    def answers(self) -> None:
        """Return when the store answers this process's token about itself, for a readiness report; one attempt.

        Raises:
            ConnectionError: The store did not admit this process, did not answer, or refused its token the question, or the
                session holds no usable login while its loop is passing.
        """
        deadline = time.monotonic() + _ANSWER_SECONDS
        try:
            honoured = self._honoured(self._login(deadline), deadline)
        except httpx.HTTPStatusError as refused:
            raise ConnectionError(f"the secret store did not admit or answer this process: it answered {refused.response.status_code}") from refused
        except httpx.HTTPError as exc:
            raise ConnectionError(f"the secret store did not answer: {type(exc).__name__}") from exc
        except _NotServedError as exc:
            raise ConnectionError(str(exc)) from exc
        if not honoured:
            raise ConnectionError(
                f"the secret store refuses this process's token the question about itself ({_ASKS_ABOUT_ITSELF}): it dropped the "
                "login, or the role's policy does not grant the question"
            )

    def close(self) -> None:
        """End the asking of every call in flight and close the connections. The login is not revoked."""
        self._closed.set()
        self._client.close()

    def _log_in_once(self, timeout: float) -> None:
        """One attempt at a login the store admits and then answers about itself.

        One it refuses the question is dropped, so the next attempt makes another: the store may have been replaced since.
        """
        deadline = time.monotonic() + timeout
        login = self._login(deadline)
        if self._honoured(login, deadline):
            return
        # Without waiting: a login in flight holds the guard, and the next attempt judges what it brings.
        if self._guard.acquire(blocking=False):
            try:
                if self._held is login:
                    self._held = None
            finally:
                self._guard.release()
        raise _NotServedError(
            "the store admitted the login and refuses its token the question about itself: it was replaced since, or the "
            f"role's policy does not grant read on {_ASKS_ABOUT_ITSELF}"
        )

    def _read_once(self, name: str, timeout: float) -> dict[str, str]:
        """One attempt: the fields of `name` under the held login."""
        deadline = time.monotonic() + timeout
        login = self._login(deadline)
        answer = self._client.get(f"/v1/{self._settings.kv_mount}/data/{name}", headers=_under(login), timeout=self._left(deadline))
        answer.raise_for_status()
        return _fields(answer)

    def _issue_once(self, mount: str, role: str, timeout: float) -> DatabaseLogin:
        """One attempt: a credential the database engine at `mount` issues as `role`, under the held login."""
        deadline = time.monotonic() + timeout
        login = self._login(deadline)
        answer = self._client.get(f"/v1/{mount}/creds/{role}", headers=_under(login), timeout=self._left(deadline))
        answer.raise_for_status()
        try:
            issued = _IssueAnswer.model_validate_json(answer.content)
        except ValidationError:
            # `from None`: a validation error quotes its input, and this input is the credential.
            raise _NotServedError("the secret store's answer is not a database credential: a username, a password and a lease") from None
        log.info("database_credential_issued", extra={"role": role, "lease_seconds": issued.lease_duration})
        return issued.data

    def _honoured(self, login: _Login, deadline: float) -> bool:
        """Whether the store answers `login` about itself.

        `False` is its 403: it dropped the token or never issued it, or the role's policy does not grant the question.
        """
        # Untraced, as every health read is: the loop asks this at each pass.
        with suppress_instrumentation():
            answer = self._client.get(f"/v1/{_ASKS_ABOUT_ITSELF}", headers=_under(login), timeout=self._left(deadline))
        if answer.status_code == httpx.codes.FORBIDDEN:
            return False
        answer.raise_for_status()
        return True

    def _login(self, deadline: float) -> _Login:
        """The login to read under: the held one, or one made now when none is usable.

        While a loop is passing, only its passes log in, so a store that is failing is asked for a login once a pass and not
        once a read.
        """
        held = self._held
        if held is not None and self._clock() < held.expires:
            return held
        with self._one_login(deadline):
            held = self._held  # another reader, or the loop, may have logged in while this one waited
            if held is not None and self._clock() < held.expires:
                return held
            if self._last_pass is not None and self._clock() - self._last_pass < _LOOP_SILENT_SECONDS:
                raise _NotServedError("this process holds no usable login to the secret store: its loop makes the next one, at its next pass")
            self._held = admitted = self._log_in(deadline)
            return admitted

    @contextmanager
    def _one_login(self, deadline: float) -> Generator[None]:
        """Hold the session's one login in flight, waiting for another reader's no longer than this attempt has left."""
        if not self._guard.acquire(timeout=self._left(deadline)):
            raise _NotServedError("another reader's login to the secret store was still in flight when this attempt ran out of time")
        try:
            yield
        finally:
            self._guard.release()

    def _log_in(self, deadline: float) -> _Login:
        settings = self._settings
        try:
            projected = read_token_file(self._token_file)
        except (OSError, UnicodeError) as exc:
            # The exception's type alone, and no chain: a decoding error carries the bytes it was given, which are a token's.
            raise _NotServedError(f"the projected token {self._token_file} is unreadable: {type(exc).__name__}") from None
        asked = self._clock()
        answer = self._client.post(f"/v1/auth/{settings.auth_mount}/login", json={"role": settings.role, "jwt": projected}, timeout=self._left(deadline))
        answer.raise_for_status()
        try:
            issued = _LoginAnswer.model_validate_json(answer.content).auth
        except ValidationError:
            # `from None`: a validation error quotes its input, and this input may hold the token.
            raise _NotServedError(
                "the secret store's login answer names no token this process takes: one an HTTP header carries, with a lease "
                f"of {_SHORTEST_LEASE_SECONDS} to {_LONGEST_LEASE_SECONDS} s (the role's token_ttl)"
            ) from None
        lease = issued.lease_duration
        login = _Login(token=issued.client_token, renew_after=asked + lease * _RENEWED_AT, expires=asked + lease * _LEASE_USED)
        log.info("secret_store_logged_in", extra={"role": settings.role, "lease_seconds": lease})
        return login

    def _report_not_renewed(self, held: _Login | None, exc: Exception) -> None:
        """Log a login not made: a warning while the held one still serves reads, an error once it does not."""
        if held is not None and self._clock() < held.expires:
            self._say_once(logging.WARNING, "secret_store_login_not_renewed", error=str(exc))
        else:
            self._say_once(logging.ERROR, "secret_store_login_lapsed", error=str(exc))

    def _say_once(self, level: int, event: str, **extra: object) -> None:
        """Log `event` unless it was already logged since the store last answered a question."""
        if event not in self._said:
            self._said.add(event)
            log.log(level, event, extra=extra)

    def _asking_again(self, retries: int, backoff: float) -> Retrying:
        """The retry every budgeted call runs under. Closing the session wakes it from a wait and ends it."""
        return Retrying(
            retry=retry_if_exception_type(_NOT_SERVED),
            stop=stop_after_attempt(retries) | stop_when_event_set(self._closed),
            wait=wait_exponential_jitter(initial=backoff, max=_LONGEST_BACKOFF_SECONDS),
            sleep=sleep_using_event(self._closed),
            before_sleep=before_sleep_log(log, logging.WARNING),
            reraise=True,
        )

    def _left(self, deadline: float) -> float:
        """The seconds an attempt has left before `deadline`; `_NotServedError` when none, or the session is closed."""
        if self._closed.is_set():
            raise _NotServedError("the session with the secret store is closed")
        left = deadline - time.monotonic()
        if left <= 0:
            raise _NotServedError("the attempt ran out of time before the secret store answered")
        return left


def _under(login: _Login) -> dict[str, str]:
    """The header a call is made under `login` with."""
    return {"X-Vault-Token": login.token.get_secret_value()}


def _trusted(ca_file: Path | None) -> ssl.SSLContext | bool:
    """What the store's certificate is checked against: the named CA alone, or httpx's default, the certifi bundle."""
    return ssl.create_default_context(cafile=str(ca_file)) if ca_file is not None else True


def _fields(answer: httpx.Response) -> dict[str, str]:
    """The fields a KV v2 read answered. An answer holding a value that is no string is refused whole."""
    try:
        return _ReadAnswer.model_validate_json(answer.content).data.data
    except ValidationError:
        # `from None`: a validation error quotes its input, and this input is the secret.
        raise _NotServedError("the secret store's answer is not a KV v2 read of string fields") from None


def secret_store_configured() -> bool:
    """Whether this process's environment names a secret store now."""
    return bool(SecretStoreSettings().address)


@asynccontextmanager
async def secret_store_session(loops: Supervisor, *, wake_seconds: float = _RENEWAL_WAKE_SECONDS) -> AsyncGenerator[SecretStore | None]:
    """This process's session, logged in before the block runs and kept so on a loop; `None` with no store configured.

    Args:
        loops: The supervisor whose loop and threads the session uses.
        wake_seconds: The seconds between two passes of the loop.

    Raises:
        RuntimeError: The store gave this process no usable login within the start's budget, so the start fails.
    """
    settings = SecretStoreSettings()
    if not settings.address:
        yield None
        return
    store = SecretStore(settings)
    try:
        await loops.threads.run(store.log_in)
        loop = loops.keep("secret-store-login", partial(_keep_logged_in, store, loops.threads, wake_seconds))
        try:
            yield store
        finally:
            loop.cancel()
            # `gather`, not an await under `suppress(CancelledError)`, which would also swallow a cancellation of this task.
            await asyncio.gather(loop, return_exceptions=True)
    finally:
        store.close()


async def _keep_logged_in(store: SecretStore, threads: ThreadSet, wake_seconds: float) -> None:
    while True:
        await asyncio.sleep(wake_seconds)
        try:
            await threads.run(store.keep_logged_in)
        except Exception:
            # The loop must go on: while it passes, no read logs in.
            log.exception("secret_store_pass_failed")


__all__ = [
    "STORE_PATH_SEGMENT",
    "DatabaseLogin",
    "SecretStore",
    "SecretStoreSettings",
    "SecretStoreUnansweredError",
    "fits_a_header",
    "secret_store_configured",
    "secret_store_session",
]
