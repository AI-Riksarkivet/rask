"""The OpenLineage run id of a commit's announcement, derived from the commit under a secret key.

A commit announced twice carries one run id, so a consumer keeps one run. The id is keyed because its other parts are
public: without the key, any writer could announce another table's next commit first, and a consumer that keeps the first
event of a run would keep the forgery. The key is never rotated, since a commit announced under two keys is two runs.
"""

import asyncio
import hashlib
import hmac
import logging
import uuid
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, Final

from lakehouse.governed.signing_key import SigningKeyUnavailableError


if TYPE_CHECKING:
    from lakehouse.governed.secrets import SecretStore
    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)

#: The secret holding the key, and its field: hex text of at least `MIN_KEY_BYTES` random bytes.
KEY_SECRET: Final = "commit-id-key"  # noqa: S105 — the secret's name, not its value
KEY_FIELD: Final = "key"
MIN_KEY_BYTES: Final = 32

#: The `app.state` attribute the lifespan publishes the holder under.
STATE: Final = "commit_ids"

#: The wait between reads of the key once it is held, and while it is not.
_REFRESH_SECONDS: Final = 300.0
_RETRY_SECONDS: Final = 15.0


def commit_run_id(key: bytes, *, table_uuid: str, branch: str | None, branch_identifier: str | None, version: int, transaction_uuid: str) -> str:
    """The run id of the commit of `version` on `branch` (`None` for main): a UUIDv8 from HMAC-SHA256 under `key`.

    The branch and version alone do not name a commit. A branch created again under its name numbers its versions again,
    which `branch_identifier` tells apart, and a restored store gives a lost commit's version to the next one, which
    `transaction_uuid` tells apart.
    """
    return _keyed_uuid(key, (table_uuid, branch or "", branch_identifier or "", str(version), transaction_uuid))


def lifecycle_run_id(key: bytes, *, table_uuid: str, operation: str, announced_at: str) -> str:
    """The run id of an announcement that makes no version (a drop, a deregister, a declare, a register, a rename).

    `announced_at` is the time the door filed the announcement before its change, so one sent later for it has the same id.
    """
    # The first field is no uuid, so this id can never equal a commit's.
    return _keyed_uuid(key, ("lifecycle", table_uuid, operation, announced_at))


def _keyed_uuid(key: bytes, fields: tuple[str, ...]) -> str:
    value = int.from_bytes(hmac.new(key, "\x1f".join(fields).encode(), hashlib.sha256).digest()[:16])
    return str(uuid.UUID(int=value, version=8))


class CommitIdKeyHolder:
    """The catalog's `commit-id-key`, read from the secret store until held and checked again every five minutes."""

    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets
        self._key: bytes | None = None
        self._reason = "the commit id key has not been resolved yet"
        self._task: asyncio.Task[None] | None = None

    @property
    def ready(self) -> bool:
        return self._key is not None

    @property
    def reason(self) -> str:
        """Why the key is not held, for `/readyz`; empty while it is. Holds no secret value."""
        return "" if self._key is not None else self._reason

    def key(self) -> bytes:
        """The key to derive under.

        Raises:
            SigningKeyUnavailableError: No key is held.
        """
        key = self._key
        if key is None:
            raise SigningKeyUnavailableError(f"the catalog cannot derive a commit's run id: {self._reason}")
        return key

    def resolve(self) -> bool:
        """Read the key once, blocking, and answer whether one is held.

        A key once held is kept, even when the store then answers another: a new key would announce every unconfirmed
        commit a second time. The change is logged as an error.
        """
        text = self._secrets.read(KEY_SECRET, retries=1).get(KEY_FIELD, "").strip()
        try:
            key = bytes.fromhex(text)
        except ValueError:
            key = b""
        if self._key is not None:
            if len(key) >= MIN_KEY_BYTES and not hmac.compare_digest(key, self._key):
                log.error("commit_id_key_changed", extra={"secret": KEY_SECRET})
            return True
        if len(key) < MIN_KEY_BYTES:
            reason = f"{KEY_SECRET} cannot be read from the secret store as {MIN_KEY_BYTES} or more hex bytes"
            if reason != self._reason:
                log.warning("commit_id_key_unresolved", extra={"reason": reason})
            self._reason = reason
            return False
        self._key, self._reason = key, ""
        log.info("commit_id_key_resolved")
        return True

    async def start(self, loops: Supervisor) -> None:
        """Read the key now, then keep reading it on a loop of `loops` until `stop`. A missing key fails no start."""
        await loops.threads.run(self.resolve)
        self._task = loops.keep("commit-id-key", partial(self._refresh_forever, loops.threads))

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _refresh_forever(self, threads: ThreadSet) -> None:
        while True:
            await asyncio.sleep(_REFRESH_SECONDS if self.ready else _RETRY_SECONDS)
            try:
                await threads.run(self.resolve)
            except Exception:
                log.exception("commit_id_key_pass_failed")


class UnkeyedCommitIds:
    """The empty key, for a stack with no secret store, where no event is signed either."""

    ready: Final = True
    reason: Final = ""

    def key(self) -> bytes:
        return b""


type CommitIds = CommitIdKeyHolder | UnkeyedCommitIds


def make_commit_ids(secrets: SecretStore | None) -> CommitIds:
    """The key holder over `secrets`, or the empty key when there is no secret store."""
    return CommitIdKeyHolder(secrets) if secrets is not None else UnkeyedCommitIds()
