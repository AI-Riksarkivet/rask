"""A service's own event-signing key: read from the secret store, and held only while its public half is published.

Each signing identity has an Ed25519 pair: the seed in the secret `signing-key-<name>`, which only its own store role may
read, and the public keys in `signing-public-<name>`, which every verifier reads. A verifier refuses an event signed with a
key that is not listed and acknowledges the refusal, so signing with an unlisted key would lose every event.
"""

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, Final, Protocol, cast

from fastapi import FastAPI, Request

from lakehouse.governed.principal import Principal
from lakehouse.governed.secrets import SecretStore, SecretStoreUnansweredError
from lakehouse.process.health import Dependency
from lakehouse.process.probes import ReadyCheck
from lakehouse.process.turns import loop_turn
from lakehouse.schemas.health import Readiness, ReadinessStatus


if TYPE_CHECKING:
    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)

#: The `app.state` attribute the holder is kept in.
SIGNING_STATE: Final = "signing"

#: The field of `signing-key-<name>` that holds the NKEY user seed.
SEED_FIELD: Final = "seed"

#: The field of `signing-public-<name>` that holds the comma-separated public NKEYs, current first.
KEYS_FIELD: Final = "keys"

#: The longest a ready signer goes between resolutions, and so before it uses a new key.
MAX_REFRESH_SECONDS: Final = 300.0

#: A key name becomes part of a secret name, a store path and a shell word.
_KEY_NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]*")

#: The bound on a verifier's one read of a published key list. Short, because it holds up the delivery of a signed event,
#: and a delivery that fails is made again.
KEY_READ_TIMEOUT_SECONDS: Final = 2.0


class SigningKeyUnavailableError(RuntimeError):
    """The service holds no signing key, so nothing may be signed.

    Never send the event unsigned: a verifier would refuse and acknowledge it, and it would be lost.
    """


class SigningKeyLike(Protocol):
    """What the holder needs of a loaded key: the public text a verifier lists, and the id that names it."""

    @property
    def public_nkey(self) -> str: ...

    @property
    def kid(self) -> str: ...


def signing_key_name(identity: str) -> str:
    """The name `identity`'s key pair is stored under: a ServiceAccount's own name, or any other identity as it is.

    The namespace is dropped, so two accounts of one name in different namespaces would share a key. The chart must name
    the same keys (`lance.signingKeys`).
    """
    try:
        principal = Principal.parse(identity)
    except ValueError:
        return identity
    return principal.subject.rpartition(":")[2] if principal.is_service else identity


def signing_key_secret(identity: str) -> str:
    """The secret holding `identity`'s private seed. The store's policies grant it by this name."""
    return f"signing-key-{signing_key_name(identity)}"


def signing_public_secret(identity: str) -> str:
    """The secret holding `identity`'s published public keys."""
    return f"signing-public-{signing_key_name(identity)}"


def secret_store_dependency(store: SecretStore, threads: ThreadSet) -> Dependency:
    """`store` as a dependency `/readyz` reports and does not require: an outage is ridden out on the keys held (ADR 0203)."""
    return Dependency(name="secret-store", read=partial(threads.run, store.answers), required=False)


def published_key_fetch(store: SecretStore | None) -> Callable[[str], Mapping[str, str]]:
    """The read that brings a verifier an identity's published key list, in one short attempt.

    It answers `{}` when the store does not serve the secret, and raises `RuntimeError` when `store` is `None`.
    """

    def fetch(identity: str) -> dict[str, str]:
        if store is None:
            raise RuntimeError("this process is configured with no secret store (RASK_SECRET_STORE_ADDR is unset), so it has no secret to read")
        return store.read(signing_public_secret(identity), timeout=KEY_READ_TIMEOUT_SECONDS, retries=1)

    return fetch


class SigningKeyHolder[KeyT: SigningKeyLike]:
    """One service's own signing key, resolved again and again on a loop and held only while it is listed."""

    def __init__(
        self,
        *,
        secrets: SecretStore,
        identity: str,
        load_key: Callable[[str], KeyT],
        parse_published: Callable[[str], Sequence[str]],
        refresh_seconds: float = MAX_REFRESH_SECONDS,
        retry_seconds: float = 15.0,
    ) -> None:
        """Build a holder that has resolved nothing yet.

        Args:
            secrets: The process's session with its secret store.
            identity: The identity this service signs as, as the chart names it.
            load_key: Turns the stored seed into a key, raising `ValueError` or `TypeError` for text that is no seed.
            parse_published: Turns the stored `keys` text into the public NKEYs it lists.
            refresh_seconds: Between resolutions while ready, at most `MAX_REFRESH_SECONDS`.
            retry_seconds: Between resolutions while not ready, at most `refresh_seconds`.

        Raises:
            ValueError: `identity`'s key name is not lower-case letters, digits and `-`, or the intervals are out of order.
        """
        if _KEY_NAME.fullmatch(signing_key_name(identity)) is None:
            raise ValueError(f"{identity!r} is not a signing identity: its key name becomes part of a secret name, so only [a-z0-9-] is read")
        if not 0 < retry_seconds <= refresh_seconds <= MAX_REFRESH_SECONDS:
            raise ValueError(f"the intervals must satisfy 0 < retry <= refresh <= {MAX_REFRESH_SECONDS}s, got {retry_seconds}s and {refresh_seconds}s")
        self._secrets = secrets
        self._identity = identity
        self._load_key = load_key
        self._parse_published = parse_published
        self._refresh_seconds = refresh_seconds
        self._retry_seconds = retry_seconds
        self._key: KeyT | None = None
        self._reason = "the signing key has not been resolved yet"
        self._task: asyncio.Task[None] | None = None

    @property
    def identity(self) -> str:
        return self._identity

    @property
    def ready(self) -> bool:
        """Whether a key is held."""
        return self._key is not None

    @property
    def reason(self) -> str:
        """Why the signer is not ready, for `/readyz`; empty while ready. It carries no secret value."""
        return "" if self._key is not None else self._reason

    def key(self) -> KeyT:
        """The key to sign with.

        Raises:
            SigningKeyUnavailableError: No key is held.
        """
        key = self._key
        if key is None:
            raise SigningKeyUnavailableError(f"{self._identity} cannot sign: {self._reason}")
        return key

    def resolve(self) -> bool:
        """Read the seed and the published list once, and hold the key they give or none; blocking.

        A store that answers replaces what is held, so a seed that is gone or malformed, or a key no longer listed, leaves no
        key. A store that does not answer leaves the held key in use while this process's login to it lasts.

        Returns:
            Whether the signer is ready after this pass.
        """
        try:
            seed = self._secrets.read_answered(signing_key_secret(self._identity), retries=1).get(SEED_FIELD, "")
            if not seed.strip():
                return self._settle(None, "the signing key cannot be read from the secret store")
            try:
                key = self._load_key(seed)
            except (TypeError, ValueError) as exc:
                return self._settle(None, f"the stored seed is not a signing key ({exc})")
            published = self._secrets.read_answered(signing_public_secret(self._identity), retries=1).get(KEYS_FIELD, "")
        except SecretStoreUnansweredError:
            # Once the login has run out, nothing says this process may still use the key.
            if self._key is not None and self._secrets.holds_login():
                return True
            return self._settle(None, "the secret store did not answer the read of the signing key, and this process holds no login it admitted")
        if key.public_nkey not in self._parse_published(published):
            return self._settle(None, f"key {key.kid} is not in {self._identity}'s published list")
        return self._settle(key, "")

    def _settle(self, key: KeyT | None, reason: str) -> bool:
        """Hold `key`, or none for `reason`, and log it when it changed."""
        before = self._key
        before_kid = before.kid if before is not None else None
        before_reason = self._reason
        self._key = key
        self._reason = reason
        if key is None:
            if reason != before_reason:
                level = logging.ERROR if before is not None else logging.WARNING
                log.log(level, "signing_key_unresolved", extra={"identity": self._identity, "reason": reason})
        elif key.kid != before_kid:
            log.info("signing_key_resolved", extra={"identity": self._identity, "kid": key.kid})
        return key is not None

    async def start(self, loops: Supervisor) -> None:
        """Resolve once now, then again on a loop of `loops` until `stop`.

        A key that does not resolve does not fail the start: the service reports itself not ready and heals on the loop.
        """
        await loops.threads.run(self.resolve)
        self._task = loops.keep(f"signing-key-{self._identity}", partial(self._refresh_forever, loops.threads))

    async def stop(self) -> None:
        """End the background loop. Safe to call when it never started."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _refresh_forever(self, threads: ThreadSet) -> None:
        while True:
            await asyncio.sleep(self._refresh_seconds if self.ready else self._retry_seconds)
            try:
                with loop_turn():
                    await threads.run(self.resolve)
            except Exception:
                # The loop must go on: the next pass is the only way a signer heals.
                log.exception("signing_key_pass_failed", extra={"identity": self._identity})


def make_signing_holder[KeyT: SigningKeyLike](
    *,
    secrets: SecretStore | None,
    identity: str,
    load_key: Callable[[str], KeyT],
    parse_published: Callable[[str], Sequence[str]],
) -> SigningKeyHolder[KeyT] | None:
    """The holder for a service that signs, or `None` for one with no secret store or no identity to sign as."""
    if secrets is None or not identity:
        return None
    return SigningKeyHolder(secrets=secrets, identity=identity, load_key=load_key, parse_published=parse_published)


#: What `/readyz` reports for a process whose lifespan never called `attach_signing`.
NEVER_WIRED_REASON: Final = "the lifespan published no signing holder, not even signing off"


class SigningNotWiredError(RuntimeError):
    """The process never called `attach_signing`, not even with `None`: a wiring fault, never "off"."""


def attach_signing[KeyT: SigningKeyLike](app: FastAPI, holder: SigningKeyHolder[KeyT] | None) -> None:
    """Keep the holder on `app.state`; `None` says the service signs nothing.

    Call it on every path that marks the process started, `None` included.
    """
    setattr(app.state, SIGNING_STATE, holder)


def signing_of(app: FastAPI) -> SigningKeyHolder[SigningKeyLike] | None:
    """The holder `attach_signing` kept on `app`, or `None` for a service that signs nothing.

    Raises:
        SigningNotWiredError: `attach_signing` was never called.
    """
    try:
        # Starlette types no state attribute.
        holder = cast("SigningKeyHolder[SigningKeyLike] | None", getattr(app.state, SIGNING_STATE))
    except AttributeError as exc:
        raise SigningNotWiredError(NEVER_WIRED_REASON) from exc
    return holder


def signing_ready_check(inner: ReadyCheck | None = None) -> ReadyCheck:
    """A `/readyz` check that adds the signing key to what `inner` reports.

    A signer with no key, and a process that never called `attach_signing`, are `unhealthy` (503): the pod gets no traffic
    and is not restarted.
    """
    said = False

    async def check(request: Request) -> Readiness:
        nonlocal said
        body = await inner(request) if inner is not None else Readiness(status=ReadinessStatus.ready)
        try:
            holder = signing_of(request.app)
        except SigningNotWiredError as exc:
            if not said:
                said = True
                log.error("missing_wire", extra={"wire": SIGNING_STATE})
            return body.model_copy(update={"status": ReadinessStatus.unhealthy, "components": {**body.components, "signing": str(exc)}})
        if holder is None or holder.ready:
            return body
        return body.model_copy(update={"status": ReadinessStatus.unhealthy, "components": {**body.components, "signing": holder.reason}})

    return check


__all__ = [
    "KEYS_FIELD",
    "KEY_READ_TIMEOUT_SECONDS",
    "MAX_REFRESH_SECONDS",
    "NEVER_WIRED_REASON",
    "SEED_FIELD",
    "SIGNING_STATE",
    "SigningKeyHolder",
    "SigningKeyLike",
    "SigningKeyUnavailableError",
    "SigningNotWiredError",
    "attach_signing",
    "make_signing_holder",
    "published_key_fetch",
    "secret_store_dependency",
    "signing_key_name",
    "signing_key_secret",
    "signing_of",
    "signing_public_secret",
    "signing_ready_check",
]
