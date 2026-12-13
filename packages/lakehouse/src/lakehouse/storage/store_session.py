"""A service's own object-store credential as a session its ServiceAccount token is exchanged for ([[XC-083]], [[XC-084]], ADR 0170).

THE SERVICE HOLDS NO KEY. Its pod projects a token for the object store's audience, the store trusts the cluster's
ServiceAccount issuer and grants the token the policy its subject names, and STS `AssumeRoleWithWebIdentity` exchanges
the token for a temporary credential under that policy (measured 2026-10-18 on RustFS 1.0.3,
`scripts/rustfs_web_identity_measure.py`). The exchange carries no signature, because the token is the
credential. The kubelet replaces the projected token before it expires, so the file is read at every exchange. The
catalog, lineage, maintenance and each backup job hold their own, under their own ServiceAccount's policy.

READS NEVER TOUCH THE STORE: `storage_options()` is built at every request, so `held_session` only peeks at what
`SESSIONS` holds, and raises `StoreCredentialUnavailableError` (503) once the session is within `_EXPIRY_MARGIN_SECONDS`
of its expiry. `StoreSession` does the exchanging: once at boot, failing the boot closed, then in a background loop that
exchanges again once half the session's life is used. A request that took the old session then still has half a session
to finish, and an STS outage shorter than that half serves nobody a 503.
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
from lakehouse.storage.credential import S3KeyPair, StoreCredentialUnavailableError
from lakehouse.storage.options import DEFAULT_REGION


if TYPE_CHECKING:
    from mypy_boto3_sts.client import STSClient
    from mypy_boto3_sts.type_defs import AssumeRoleWithWebIdentityRequestTypeDef

    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)

#: Between the background loop's looks at whether the session is due. A due exchange that failed is retried at this cadence.
_WAKE_SECONDS: Final = 15.0
#: A session this close to its expiry is not handed out: a request signed with it could outlive it.
_EXPIRY_MARGIN_SECONDS: Final = 60.0
#: The boot exchange waits out a store, an identity provider and a provisioning hook that are still starting (the hook
#: writes the policy the token's subject names), then fails the boot: a pod that never gets a session must not serve.
_BOOT_ATTEMPTS: Final = 20
_BOOT_DELAY_SECONDS: Final = 3.0
#: What an exchange can fail with: the token could not be read, STS refused it, or STS did not answer.
EXCHANGE_FAILURES: Final = (IdentityTokenUnavailableError, ClientError, BotoCoreError)


def _log_boot_retry(retry_state: RetryCallState) -> None:
    """Name each failed boot exchange that is tried again, and why it failed."""
    failed = retry_state.outcome.exception() if retry_state.outcome is not None else None
    log.warning("store_session_boot_retry", extra={"attempt": retry_state.attempt_number, "error": str(failed)})


#: How long a session lasts; RustFS takes 900 to 43,200 s (`rustfs@1.0.3:rustfs/src/admin/handlers/sts.rs:64-83`).
type SessionSeconds = Annotated[int, Field(ge=900, le=43200)]


class WebIdentity(BaseModel):
    """Where a service's token is projected, the STS it is exchanged at, and the role the store maps it to."""

    model_config = ConfigDict(frozen=True)

    token_file: Path
    #: `None` leaves botocore to resolve AWS's regional STS.
    endpoint: str | None
    region: str
    #: The role AWS assumes; a store that binds the policy by the token's subject (RustFS) ignores it, and boto3 requires it.
    role_arn: str


class IssuedSession(BaseModel):
    """What STS answered: the temporary credential and the moment it expires."""

    model_config = ConfigDict(frozen=True)

    key_pair: S3KeyPair
    expiration: datetime


@cache
def _sts(region: str, endpoint: str | None) -> STSClient:
    """One unsigned STS client per endpoint; botocore clients are thread-safe, and building one costs a model load."""
    from lakehouse.storage.sts import sts_client

    return sts_client(region=region, endpoint=endpoint)


def exchange(identity: WebIdentity, *, session_name: str, duration_seconds: int, policy: str | None = None) -> IssuedSession:
    """Exchange the token the file holds now for a session of ``duration_seconds``, narrowed by ``policy`` when given. Blocking.

    Raises:
        IdentityTokenUnavailableError: The token file is missing or empty.
        ClientError: STS refused the exchange.
        BotoCoreError: STS did not answer.
    """
    request: AssumeRoleWithWebIdentityRequestTypeDef = {
        "RoleArn": identity.role_arn,
        "RoleSessionName": session_name,
        "WebIdentityToken": read_identity_token(identity.token_file),
        "DurationSeconds": duration_seconds,
    }
    if policy is not None:
        request["Policy"] = policy
    credentials = _sts(identity.region, identity.endpoint).assume_role_with_web_identity(**request)["Credentials"]
    return IssuedSession(
        key_pair=S3KeyPair(
            access_key_id=credentials["AccessKeyId"],
            secret_access_key=SecretStr(credentials["SecretAccessKey"]),
            session_token=SecretStr(credentials["SessionToken"]),
        ),
        expiration=credentials["Expiration"],
    )


class _Held(BaseModel):
    model_config = ConfigDict(frozen=True)

    key_pair: S3KeyPair
    issued_at: float
    expires_at: float


class SessionCache:
    """The session each identity holds, timed on this process's own clock.

    A session is held for the duration it was asked for, counted on ``clock`` from the moment it was asked for. No wall
    clock enters, so a pod whose clock disagrees with the store's still renews in time. The store grants the duration
    whole: RustFS ends a session at its own now plus the duration, within 900-43,200 s
    (`rustfs@1.0.3:rustfs/src/admin/handlers/sts.rs:409-416`), and AWS refuses a duration the role does not allow rather
    than shortening it.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._held: dict[WebIdentity, _Held] = {}
        #: How many starts keep each identity's session renewed now (:meth:`keep`, :meth:`release`).
        self._keepers: dict[WebIdentity, int] = {}
        self._lock = threading.Lock()

    def now(self) -> float:
        """The moment to count a session from, read before it is asked for."""
        return self._clock()

    def hold(self, identity: WebIdentity, key_pair: S3KeyPair, *, asked_at: float, lifetime_seconds: float) -> None:
        """Hold ``key_pair`` for ``lifetime_seconds`` from ``asked_at``, a reading of `now`, while a start keeps ``identity``'s
        session (:meth:`keep`).

        An exchange runs on a worker thread, which goes on after its start is cancelled or its renewal loop stopped, so it
        can answer once the identity's last start has counted out; it then holds nothing, and no signer is handed a
        session no start renews.
        """
        held = _Held(key_pair=key_pair, issued_at=asked_at, expires_at=asked_at + lifetime_seconds)
        with self._lock:
            if self._keepers.get(identity, 0) > 0:
                self._held = {**self._held, identity: held}

    def peek(self, identity: WebIdentity) -> S3KeyPair | None:
        """The session ``identity`` holds, unless it is within `_EXPIRY_MARGIN_SECONDS` of expiring."""
        held = self._held.get(identity)
        if held is None or self._clock() >= held.expires_at - _EXPIRY_MARGIN_SECONDS:
            return None
        return held.key_pair

    def due(self, identity: WebIdentity) -> bool:
        """Whether ``identity`` holds no session, or half of the one it holds is used."""
        held = self._held.get(identity)
        return held is None or self._clock() >= (held.issued_at + held.expires_at) / 2

    def keep(self, identity: WebIdentity) -> None:
        """Count one more start keeping ``identity``'s session renewed; the session stays held while any start does."""
        with self._lock:
            self._keepers[identity] = self._keepers.get(identity, 0) + 1

    def release(self, identity: WebIdentity) -> None:
        """Count a start of ``identity`` out. The last one out drops the session, so a signer that asks for it next finds
        none (:meth:`peek`)."""
        with self._lock:
            keepers = self._keepers.pop(identity, 0) - 1
            if keepers > 0:
                self._keepers[identity] = keepers
                return
            self._held = {held: session for held, session in self._held.items() if held != identity}


#: The process's sessions, one per identity. ONE PER PROCESS BY DESIGN: a pod projects one token, so its process holds
#: one session per identity, and every signer reads it through the process's settings (`key_pair_in_force`, which each
#: service's cached settings call), not through a start. Starts of one identity in one process share its session: each
#: counts itself in and out (:meth:`SessionCache.keep`, :meth:`SessionCache.release`), and the last one out drops it. A
#: test that drives the expiry replaces it with one on its own clock.
SESSIONS = SessionCache()


def held_session(identity: WebIdentity) -> S3KeyPair:
    """The session ``identity`` holds while it is unexpired. Never calls STS.

    Raises:
        StoreCredentialUnavailableError: No session was exchanged, or it is within `_EXPIRY_MARGIN_SECONDS` of expiring.
    """
    key_pair = SESSIONS.peek(identity)
    if key_pair is None:
        raise StoreCredentialUnavailableError(f"no unexpired object-store session is held for the token at {identity.token_file}, so nothing is signed with it")
    return key_pair


def key_pair_in_force(identity: WebIdentity | None, env_pair: S3KeyPair) -> S3KeyPair:
    """What a process signs with: the session its token was exchanged for, or ``env_pair`` when it projects no token and
    the chart named it no secret store.

    A PROCESS WITH A SECRET STORE IS HANDED NO ENVIRONMENT PAIR. The store is what a deployment is given, and a pair
    beside it would be a secret in a deployment's environment, so nothing signs with one there: not a service, which its
    start already refuses (`require_env_pair`), and not a tool run beside it that never starts one. The pair is the
    offline and Dagger lanes', which name no secret store (ADR 0170).

    Raises:
        StoreCredentialUnavailableError: The process projects a token and holds no unexpired session, or projects none
            where a secret store is named (503).
    """
    if identity is not None:
        return held_session(identity)
    if secret_store_configured():
        raise StoreCredentialUnavailableError(
            "a process with a secret store (RASK_SECRET_STORE_ADDR) signs with its ServiceAccount token alone, and projects none"
        )
    return env_pair


def require_one_store_identity(identity: WebIdentity | None, *, env_pair: S3KeyPair, prefix: str) -> None:
    """Refuse a projected token that would be sent to AWS's STS, or that has a key pair beside it.

    A service signs with the sessions its ServiceAccount token is exchanged for, or, with no token (the offline and Dagger
    lanes), with the environment's pair, never both: a pair beside the token is a second identity. Without an STS
    endpoint boto3 resolves the PUBLIC AWS STS endpoint and would POST the token there (audit 2026-07-14), so the endpoint
    is named, never defaulted (ADR 0170).

    Args:
        identity: The service's token and STS, ``None`` when it projects no token.
        env_pair: The pair its environment names, empty halves where it names none.
        prefix: The service's variable prefix (``LANCE``, ``LINEAGE``, ``MAINTENANCE``), which each refusal names.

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


#: The acknowledgement a service needs before it signs with a static key pair from its environment.
_STATIC_KEY_ACKNOWLEDGEMENT: Final = "RASK_INSECURE_ALLOW_STATIC_STORE_KEY"


def require_env_pair(settings: StoreIdentitySettings, *, prefix: str) -> None:
    """Refuse to boot a service that projects no token unless the chart named it no secret store, both halves of its
    environment's pair are set, and an operator acknowledged signing with them.

    A SERVICE WITH A SECRET STORE SIGNS WITH ITS TOKEN ALONE, and no acknowledgement lifts that: the store is what a
    deployment is given, and a pair beside it would be a secret in a deployment's environment. The pair is the offline
    and Dagger lanes', which name no secret store (ADR 0170).

    An empty secret would fail every request with a `SignatureDoesNotMatch` rather than a startup error. The key id is
    refused too: any default for it would be the store's root account, whose credential reaches every tenant's bytes
    and the records that govern the services themselves. A credential is a pair, and refusing one half leaves the other
    unguarded. A whole pair is a static key that never rotates, where a deployment's identity is its ServiceAccount token
    (ADR 0170), so it signs only where :data:`_STATIC_KEY_ACKNOWLEDGEMENT` says an operator meant it: the offline and
    Dagger lanes and the side stacks, which project no token. The chart renders no pair and no acknowledgement.

    Raises:
        ValueError: The service has a secret store, a half of the pair is missing, or nobody acknowledged a static pair.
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
    """A settings class's ``alias_generator`` that names each field it gives no alias of its own ``<PREFIX>_<FIELD>``: the
    variable its ``env_prefix`` reads it from, so a service mixing in `StoreIdentitySettings` reads and validates those
    fields under the names it reads its own."""
    return lambda field: f"{prefix}_{field.upper()}"


class StoreIdentitySettings(BaseSettings):
    """A service's identity at the object store ([[XC-083]], [[XC-084]], ADR 0170), mixed into its settings and read under
    its own prefix (`env_alias`): ``<PREFIX>_S3_WEB_IDENTITY_TOKEN_FILE`` and the rest.

    Its ServiceAccount token, projected for the store's audience, is exchanged at ``s3_sts_endpoint`` for the sessions it
    signs with, and it then holds no key. A service that projects none (the offline and Dagger lanes, the secret store
    off) signs with the environment's pair. The service's own validator refuses the identities the module's `require_*`
    functions refuse.
    """

    #: The ServiceAccount token the pod projects for the store's audience; unset in a lane that projects none.
    s3_web_identity_token_file: Path | None = None
    #: The STS the token is exchanged at; named whenever a token is, never defaulted (`require_one_store_identity`).
    s3_sts_endpoint: str | None = None
    #: The role the token is exchanged for. AWS assumes it; a store that grants the policy the token's subject names
    #: (RustFS, measured 2026-10-18 by `scripts/rustfs_web_identity_measure.py`) ignores it, and boto3 requires one.
    s3_assume_role_arn: str = "arn:aws:iam::000000000000:role/rask"
    #: How long a session lasts. It is renewed at half its life, so a request that took the old one still has half to finish.
    s3_session_seconds: SessionSeconds = 3600
    #: The pair the service signs with when it projects no token: the offline and Dagger lanes' fixture.
    s3_access_key_id: str = ""
    s3_secret_access_key: SecretStr = SecretStr("")
    #: AN ACKNOWLEDGEMENT, NOT A SWITCH: the pair signs only where an operator said a static key is what they meant
    #: (`require_env_pair`), as `RASK_INSECURE_ALLOW_UNAUTHENTICATED` says it of authentication off.
    insecure_allow_static_store_key: bool = Field(default=False, alias=_STATIC_KEY_ACKNOWLEDGEMENT)
    s3_region: str = DEFAULT_REGION

    @property
    def web_identity(self) -> WebIdentity | None:
        """The service's identity at the store, or ``None`` when it signs with the environment's pair."""
        if self.s3_web_identity_token_file is None:
            return None
        return WebIdentity(token_file=self.s3_web_identity_token_file, endpoint=self.s3_sts_endpoint, region=self.s3_region, role_arn=self.s3_assume_role_arn)

    @property
    def env_pair(self) -> S3KeyPair:
        """The pair the environment names, the offline and Dagger lanes' alone."""
        return S3KeyPair(access_key_id=self.s3_access_key_id, secret_access_key=self.s3_secret_access_key)


class StoreSession:
    """Keeps a service's object-store session unexpired: exchanged at boot, exchanged again once half its life is used."""

    def __init__(self, identity: WebIdentity, *, session_name: str, duration_seconds: int, wake_seconds: float = _WAKE_SECONDS) -> None:
        self._identity = identity
        self._session_name = session_name
        self._duration_seconds = duration_seconds
        self._wake_seconds = wake_seconds
        self._expired = False
        self._task: asyncio.Task[None] | None = None
        #: Whether this start counts among the identity's keepers (:meth:`SessionCache.keep`), from its boot exchange to `stop`.
        self._kept = False

    def _exchange_and_hold(self) -> IssuedSession:
        asked_at = SESSIONS.now()
        issued = exchange(self._identity, session_name=self._session_name, duration_seconds=self._duration_seconds)
        SESSIONS.hold(self._identity, issued.key_pair, asked_at=asked_at, lifetime_seconds=self._duration_seconds)
        return issued

    def exchange_at_boot(self) -> None:
        """Exchange the token, waiting out a store or a policy that is still being provisioned. Blocking.

        Raises:
            RuntimeError: Every attempt failed. The boot fails closed: no service signs with a session it does not hold.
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
        """Exchange again if half the session's life is used. Blocking: one STS call.

        A failed exchange leaves the held session to its expiry, after which `held_session` refuses.

        Returns:
            Whether STS was asked and issued a session.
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
        # Logged at ERROR once, when the held session runs out: a failed exchange every wake would repeat itself.
        if SESSIONS.peek(self._identity) is not None:
            log.warning("store_session_renewal_failed", extra={"error": error})
        elif not self._expired:
            self._expired = True
            log.error("store_session_expired", extra={"error": error})

    async def start(self, loops: Supervisor) -> None:
        """Exchange at boot, then keep the session renewed by a loop of ``loops`` until `stop`, each exchange on ``loops``'
        own threads.

        Counted among the identity's keepers before its boot exchange begins, so another start's stop while this one
        exchanges leaves the identity's session held, and counted out again when the exchange fails.

        Raises:
            RuntimeError: The boot exchange failed; see `exchange_at_boot`.
        """
        SESSIONS.keep(self._identity)
        try:
            await loops.threads.run(self.exchange_at_boot)
        except BaseException:
            SESSIONS.release(self._identity)
            raise
        self._kept = True
        self._task = loops.keep("store-session", partial(self._wake_forever, loops.threads))

    async def stop(self) -> None:
        """End the background loop and count this start out of its identity's session, which the identity's last start to
        stop drops. Safe to call when it never started."""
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
                # A fault in one pass must not end the loop: the next pass is the only way the session is renewed.
                log.exception("store_session_pass_failed")


async def start_store_session(identity: WebIdentity | None, *, session_name: str, duration_seconds: int, loops: Supervisor) -> StoreSession | None:
    """Exchange ``identity``'s token at boot and keep its session renewed on a loop of ``loops``, or ``None`` for a service
    that projects no token.

    The caller stops what this returns when its lifespan ends.

    Raises:
        RuntimeError: The boot exchange failed; see `StoreSession.exchange_at_boot`.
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
