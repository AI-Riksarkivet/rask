"""A service's object-store session, which its projected ServiceAccount token is exchanged for (ADR 0170).

The service holds no store key. `StoreSession` exchanges the token at boot and again once half the session's life is used,
so a request that took the old session has time to finish. `held_session` reads what is held, and never calls STS.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final

from botocore.exceptions import BotoCoreError, ClientError  # noqa: TID251 — an exchange with STS, which is no store call
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings
from tenacity import RetryCallState, Retrying, retry_if_exception_type, stop_after_attempt, wait_fixed

from lakehouse.governed.machine_identity import IdentityTokenUnavailableError, read_identity_token
from lakehouse.governed.secrets import secret_store_configured
from lakehouse.storage.client import DEFAULT_REGION
from lakehouse.storage.credential import S3KeyPair, StoreCredentialUnavailableError
from lakehouse.storage.errors import StoreUnansweredError
from lakehouse.storage.sts import sts_client


if TYPE_CHECKING:
    from mypy_boto3_sts.client import STSClient
    from mypy_boto3_sts.type_defs import AssumeRoleWithWebIdentityRequestTypeDef

    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)

#: How often the background loop checks whether the session is due, and so how often a failed exchange is retried.
_WAKE_SECONDS: Final = 15.0
#: A session this close to its expiry is not handed out: a request signed with it could outlive it.
_EXPIRY_MARGIN_SECONDS: Final = 60.0
#: How long the boot waits for a store or an identity provider that is still starting, before it fails.
_BOOT_ATTEMPTS: Final = 20
_BOOT_DELAY_SECONDS: Final = 3.0
#: What an exchange can fail with: the token could not be read, STS refused it, STS did not answer, or its answer holds no
#: session that can be read.
EXCHANGE_FAILURES: Final = (IdentityTokenUnavailableError, ClientError, BotoCoreError, StoreUnansweredError)


def _log_boot_retry(retry_state: RetryCallState) -> None:
    failed = retry_state.outcome.exception() if retry_state.outcome is not None else None
    log.warning("store_session_boot_retry", extra={"attempt": retry_state.attempt_number, "error": str(failed)})


#: How long a session lasts, within what RustFS 1.0.3 accepts.
type SessionSeconds = Annotated[int, Field(ge=900, le=43200)]


class WebIdentity(BaseModel):
    """Where a service's token is projected, the STS it is exchanged at, and the role asked for."""

    model_config = ConfigDict(frozen=True)

    token_file: Path
    #: `None` for AWS's own STS in the region.
    endpoint: str | None
    region: str
    #: The role AWS assumes. RustFS ignores it and grants by the token's subject, but boto3 requires one.
    role_arn: str


class IssuedSession(BaseModel):
    """What STS answered: the temporary credential and when it expires."""

    model_config = ConfigDict(frozen=True)

    key_pair: S3KeyPair
    expiration: datetime


@cache
def _sts(region: str, endpoint: str | None) -> STSClient:
    """The process's one STS client for each endpoint; threads may share it."""
    return sts_client(region=region, endpoint=endpoint)


def exchange(identity: WebIdentity, *, session_name: str, duration_seconds: int, policy: str | None = None) -> IssuedSession:
    """Exchange the token for a session of `duration_seconds`, narrowed by `policy` when given; blocking.

    The token file is read at every call, because the kubelet replaces it before it expires.

    Raises:
        IdentityTokenUnavailableError: The token file is missing or empty.
        ClientError: STS refused the exchange, or the last of its answers was a 500 or more.
        BotoCoreError: STS did not answer.
        StoreUnansweredError: The answer cannot be read or holds no whole session, as a gateway's own page.
    """
    request: AssumeRoleWithWebIdentityRequestTypeDef = {
        "RoleArn": identity.role_arn,
        "RoleSessionName": session_name,
        "WebIdentityToken": read_identity_token(identity.token_file),
        "DurationSeconds": duration_seconds,
    }
    if policy is not None:
        request["Policy"] = policy
    sts = _sts(identity.region, identity.endpoint)
    try:
        credentials = sts.assume_role_with_web_identity(**request)["Credentials"]
        return IssuedSession(
            key_pair=S3KeyPair(
                access_key_id=credentials["AccessKeyId"],
                secret_access_key=SecretStr(credentials["SecretAccessKey"]),
                session_token=SecretStr(credentials["SessionToken"]),
            ),
            expiration=credentials["Expiration"],
        )
    except KeyError, ValueError:
        # `from None`: a validation error quotes its input, and this input is the credential.
        raise StoreUnansweredError("exchanging the token: what STS answered holds no session that can be read") from None


class _Held(BaseModel):
    model_config = ConfigDict(frozen=True)

    key_pair: S3KeyPair
    issued_at: float
    expires_at: float


class SessionCache:
    """The session each identity holds, for as long as a start of that identity keeps it.

    A session's life is counted on this process's own clock from the moment it was asked for, so a pod whose wall clock
    disagrees with the store's still renews in time.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._held: dict[WebIdentity, _Held] = {}
        #: How many starts keep each identity's session renewed now.
        self._keepers: dict[WebIdentity, int] = {}
        self._lock = threading.Lock()

    def now(self) -> float:
        """The moment to count a session from; read it before asking for the session."""
        return self._clock()

    def hold(self, identity: WebIdentity, key_pair: S3KeyPair, *, asked_at: float, lifetime_seconds: float) -> None:
        """Hold `key_pair` for `lifetime_seconds` from `asked_at`; do nothing when no start keeps `identity`.

        An exchange runs on a worker thread and may answer after its start has stopped. Its session would then never be
        renewed, so it is not held.
        """
        held = _Held(key_pair=key_pair, issued_at=asked_at, expires_at=asked_at + lifetime_seconds)
        with self._lock:
            if self._keepers.get(identity, 0) > 0:
                self._held = {**self._held, identity: held}

    def peek(self, identity: WebIdentity) -> S3KeyPair | None:
        """The session `identity` holds, or `None` within `_EXPIRY_MARGIN_SECONDS` of its expiry."""
        held = self._held.get(identity)
        if held is None or self._clock() >= held.expires_at - _EXPIRY_MARGIN_SECONDS:
            return None
        return held.key_pair

    def due(self, identity: WebIdentity) -> bool:
        """Whether `identity` holds no session, or has used half the life of the one it holds."""
        held = self._held.get(identity)
        return held is None or self._clock() >= (held.issued_at + held.expires_at) / 2

    def keep(self, identity: WebIdentity) -> None:
        """Count one more start that keeps the session of `identity`."""
        with self._lock:
            self._keepers[identity] = self._keepers.get(identity, 0) + 1

    def release(self, identity: WebIdentity) -> None:
        """Count one start of `identity` out; the last one out drops the session."""
        with self._lock:
            keepers = self._keepers.pop(identity, 0) - 1
            if keepers > 0:
                self._keepers[identity] = keepers
                return
            self._held = {held: session for held, session in self._held.items() if held != identity}


#: The process's sessions, one per identity, shared by every start of that identity.
SESSIONS = SessionCache()


def held_session(identity: WebIdentity) -> S3KeyPair:
    """The unexpired session `identity` holds.

    Raises:
        StoreCredentialUnavailableError: No session is held, or it is within `_EXPIRY_MARGIN_SECONDS` of its expiry.
    """
    key_pair = SESSIONS.peek(identity)
    if key_pair is None:
        raise StoreCredentialUnavailableError(f"no unexpired object-store session is held for the token at {identity.token_file}, so nothing is signed with it")
    return key_pair


def key_pair_in_force(identity: WebIdentity | None, env_pair: S3KeyPair) -> S3KeyPair:
    """What the process signs with: the session of `identity`, or `env_pair` when it projects no token.

    `env_pair` is for test lanes with no secret store. Where one is configured it is never used, because a deployment holds no
    secret in its environment.

    Raises:
        StoreCredentialUnavailableError: No unexpired session is held, or no token is projected where a secret store is
            configured.
    """
    if identity is not None:
        return held_session(identity)
    if secret_store_configured():
        raise StoreCredentialUnavailableError(
            "a process with a secret store (RASK_SECRET_STORE_ADDR) signs with its ServiceAccount token alone, and projects none"
        )
    return env_pair


def require_one_store_identity(identity: WebIdentity | None, *, env_pair: S3KeyPair, prefix: str) -> None:
    """Refuse a projected token with no STS endpoint, or with a key pair beside it.

    Without an endpoint boto3 would send the token to AWS's public STS. A key pair beside the token is a second identity.

    Args:
        identity: The service's token and STS, or `None` when it projects no token, which is accepted.
        env_pair: The pair its environment names, with empty halves where it names none.
        prefix: The prefix of the service's variables, such as `LANCE`, for the message.

    Raises:
        ValueError: The token names no STS endpoint, or a key pair stands beside it.
    """
    if identity is None:
        return
    token = f"{prefix}_S3_WEB_IDENTITY_TOKEN_FILE"
    if identity.endpoint is None:
        raise ValueError(f"{prefix}_S3_STS_ENDPOINT is required with {token} (else the token would be sent to the public AWS STS endpoint)")
    if env_pair.access_key_id or env_pair.secret_access_key.get_secret_value():
        raise ValueError(f"a key pair beside {token} is a second identity: this service signs only with sessions its token is exchanged for")


#: What an operator sets to let a service sign with a static key pair from its environment.
_STATIC_KEY_ACKNOWLEDGEMENT: Final = "RASK_INSECURE_ALLOW_STATIC_STORE_KEY"


def require_env_pair(settings: StoreIdentitySettings, *, prefix: str) -> None:
    """Refuse a service that projects no token, unless it may sign with the static pair in its environment.

    It may only where no secret store is configured, both halves of the pair are set, and an operator acknowledged a static
    key, which never rotates. Neither half has a default: a default key id would be the store's root account, which reaches
    every tenant's bytes.

    Raises:
        ValueError: One of the three does not hold.
    """
    if secret_store_configured():
        raise ValueError(
            f"a service with a secret store (RASK_SECRET_STORE_ADDR) signs with its ServiceAccount token alone: set {prefix}_S3_WEB_IDENTITY_TOKEN_FILE"
        )
    env_pair = settings.env_pair
    if not env_pair.access_key_id:
        raise ValueError(f"{prefix}_S3_ACCESS_KEY_ID is required when the service projects no token ({prefix}_S3_WEB_IDENTITY_TOKEN_FILE)")
    if not env_pair.secret_access_key.get_secret_value():
        raise ValueError(f"{prefix}_S3_SECRET_ACCESS_KEY is required when the service projects no token ({prefix}_S3_WEB_IDENTITY_TOKEN_FILE)")
    if not settings.insecure_allow_static_store_key:
        raise ValueError(
            f"this service would sign with the static key pair {prefix}_S3_ACCESS_KEY_ID names, which never rotates: a deployment's "
            f"store identity is its ServiceAccount token ({prefix}_S3_WEB_IDENTITY_TOKEN_FILE). Set {_STATIC_KEY_ACKNOWLEDGEMENT}=true "
            "to declare that a static key is what you meant."
        )


def env_alias(prefix: str) -> Callable[[str], str]:
    """An `alias_generator` that names each settings field `<PREFIX>_<FIELD>`, the variable it is read from.

    A service that mixes in `StoreIdentitySettings` needs it, so those fields are read under its own prefix.
    """
    return lambda field: f"{prefix}_{field.upper()}"


class StoreIdentitySettings(BaseSettings):
    """A service's identity at the object store, mixed into its settings and read under its own prefix (`env_alias`).

    These settings check nothing: the service's own validator must call `require_one_store_identity` and `require_env_pair`.
    """

    #: The token the pod projects for the store; unset where none is projected.
    s3_web_identity_token_file: Path | None = None
    #: The STS the token is exchanged at; required with a token.
    s3_sts_endpoint: str | None = None
    #: The role AWS assumes. RustFS ignores it, but boto3 requires one.
    s3_assume_role_arn: str = "arn:aws:iam::000000000000:role/rask"
    #: How long a session lasts; it is renewed at half its life.
    s3_session_seconds: SessionSeconds = 3600
    #: The static pair to sign with where no token is projected.
    s3_access_key_id: str = ""
    s3_secret_access_key: SecretStr = SecretStr("")
    #: Whether an operator accepts a static key; it turns nothing on by itself.
    insecure_allow_static_store_key: bool = Field(default=False, alias=_STATIC_KEY_ACKNOWLEDGEMENT)
    s3_region: str = DEFAULT_REGION

    @property
    def web_identity(self) -> WebIdentity | None:
        """The service's identity at the store, or `None` when it projects no token."""
        if self.s3_web_identity_token_file is None:
            return None
        return WebIdentity(token_file=self.s3_web_identity_token_file, endpoint=self.s3_sts_endpoint, region=self.s3_region, role_arn=self.s3_assume_role_arn)

    @property
    def env_pair(self) -> S3KeyPair:
        """The static pair the environment names, with empty halves where it names none."""
        return S3KeyPair(access_key_id=self.s3_access_key_id, secret_access_key=self.s3_secret_access_key)


class StoreSession:
    """Keeps one identity's object-store session unexpired from `start` to `stop`."""

    def __init__(self, identity: WebIdentity, *, session_name: str, duration_seconds: int, wake_seconds: float = _WAKE_SECONDS) -> None:
        self._identity = identity
        self._session_name = session_name
        self._duration_seconds = duration_seconds
        self._wake_seconds = wake_seconds
        self._expired = False
        self._task: asyncio.Task[None] | None = None
        #: Whether `stop` still has to count this start out of `SESSIONS`.
        self._kept = False

    def _exchange_and_hold(self) -> IssuedSession:
        asked_at = SESSIONS.now()
        issued = exchange(self._identity, session_name=self._session_name, duration_seconds=self._duration_seconds)
        SESSIONS.hold(self._identity, issued.key_pair, asked_at=asked_at, lifetime_seconds=self._duration_seconds)
        return issued

    def exchange_at_boot(self) -> None:
        """Exchange the token, retrying while the store or its policies are still being set up; blocking.

        Raises:
            RuntimeError: Every attempt failed, so the service must not start.
        """
        waiting = Retrying(
            retry=retry_if_exception_type(EXCHANGE_FAILURES),
            stop=stop_after_attempt(_BOOT_ATTEMPTS),
            wait=wait_fixed(_BOOT_DELAY_SECONDS),
            before_sleep=_log_boot_retry,
            reraise=True,
        )
        try:
            issued = waiting(self._exchange_and_hold)
        except EXCHANGE_FAILURES as exc:
            raise RuntimeError(f"the object store exchanged no session for the token at {self._identity.token_file}: {exc}") from exc
        log.info("store_session_issued", extra={"session_name": self._session_name, "expiration": issued.expiration.isoformat()})

    def refresh_if_due(self) -> bool:
        """Exchange again if half the session's life is used; blocking.

        A failed exchange is logged, and the held session serves until it expires.

        Returns:
            Whether a new session was issued.
        """
        if not SESSIONS.due(self._identity):
            return False
        try:
            self._exchange_and_hold()
        except EXCHANGE_FAILURES as exc:
            self._report_failed(str(exc))
            return False
        self._expired = False
        return True

    def _report_failed(self, error: str) -> None:
        """Log a failed renewal: a warning while the held session serves, and one error once it has run out."""
        if SESSIONS.peek(self._identity) is not None:
            log.warning("store_session_renewal_failed", extra={"error": error})
        elif not self._expired:
            self._expired = True
            log.error("store_session_expired", extra={"error": error})

    async def start(self, loops: Supervisor) -> None:
        """Exchange at boot, then keep the session renewed on a loop of `loops` until `stop`.

        Raises:
            RuntimeError: The boot exchange failed.
        """
        # Counted in first, so another start's `stop` during this exchange does not drop the session.
        SESSIONS.keep(self._identity)
        try:
            await loops.threads.run(self.exchange_at_boot)
        except BaseException:
            SESSIONS.release(self._identity)
            raise
        self._kept = True
        self._task = loops.keep("store-session", partial(self._wake_forever, loops.threads))

    async def stop(self) -> None:
        """End the renewals and give up this start's hold on the session; safe to call twice, or without a start."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._kept:
            self._kept = False
            SESSIONS.release(self._identity)

    async def _wake_forever(self, threads: ThreadSet) -> None:
        while True:
            await asyncio.sleep(self._wake_seconds)
            try:
                await threads.run(self.refresh_if_due)
            except Exception:
                # The loop must go on: nothing else renews the session.
                log.exception("store_session_pass_failed")


async def start_store_session(identity: WebIdentity | None, *, session_name: str, duration_seconds: int, loops: Supervisor) -> StoreSession | None:
    """Start keeping a session for `identity`, which the caller stops; `None` for a service that projects no token.

    Raises:
        RuntimeError: The boot exchange failed.
    """
    if identity is None:
        return None
    session = StoreSession(identity, session_name=session_name, duration_seconds=duration_seconds)
    await session.start(loops)
    return session


__all__ = [
    "EXCHANGE_FAILURES",
    "SESSIONS",
    "IssuedSession",
    "SessionCache",
    "SessionSeconds",
    "StoreIdentitySettings",
    "StoreSession",
    "WebIdentity",
    "env_alias",
    "exchange",
    "held_session",
    "key_pair_in_force",
    "require_env_pair",
    "require_one_store_identity",
    "start_store_session",
]
