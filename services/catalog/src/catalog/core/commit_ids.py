"""The OpenLineage run id of a commit's announcement: derived from the commit, keyed by a secret only the catalog reads ([[LH-497]]).

A committed version is announced as a run whose id the catalog derives from the commit itself: the table's uuid, the
ref it landed on, that ref's incarnation, the version, and the uuid of the transaction Lance recorded for the commit
(``lance_docs/lance/format/table/transaction.md`` § Transaction Types: "a ``uuid`` field uniquely identifying the
transaction"), read back from the version with ``LanceDataset.read_transaction``. The original announcement and a
re-announcement the reconciler makes from the version log (`catalog.services.commit_reconcile`) read the one transaction,
so they carry the same id, and a follower that keys a run's terminal state on ``<runId>@COMPLETE`` keeps one however many
arrive. Two commits that held one version number carry two ids: a restore of the store and the catalog's database to a
point before a commit gives its version number to the next commit (docs/runbooks/RUNBOOK-restore.md), and the
coordinates alone would announce that commit under the id of the one it replaced, which a follower acting on an id once,
and the bus inside its duplicate window, would drop.

THE DERIVATION IS KEYED (owner, 2026-10-25). A follower that keeps the first event it took under a run id keeps that one,
and a producer other than the catalog may publish a RunEvent with any run id. A run id computable from public facts (a
table's uuid is answered by DescribeTable and named on every feed row) would let a writer of one table publish another
table's next commit ids first, and such a follower would keep the forgery in the commit's place. HMAC-SHA256 under ``commit-id-key``, a secret the
catalog alone reads from the store, keeps the id deterministic for the catalog and unguessable to every other producer.

The key is never rotated: a commit announced under the old key and found again under a new one would be announced a
second time. A stack with no secret store derives under the empty key, as it emits unsigned: nothing there authenticates
a producer, so nothing is protected by a key it cannot hold.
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

#: The secret holding the key, and its field: hex text of at least :data:`MIN_KEY_BYTES` random bytes.
KEY_SECRET: Final = "commit-id-key"  # noqa: S105 — the secret's name, not its value
KEY_FIELD: Final = "key"
MIN_KEY_BYTES: Final = 32

#: The `app.state` attribute the lifespan publishes the holder under.
STATE: Final = "commit_ids"

#: Between resolutions once the key is held, and while it is not.
_REFRESH_SECONDS: Final = 300.0
_RETRY_SECONDS: Final = 15.0


def commit_run_id(key: bytes, *, table_uuid: str, branch: str | None, branch_identifier: str | None, version: int, transaction_uuid: str) -> str:
    """The run id of the announcement of the commit whose transaction is ``transaction_uuid``, at ``version`` of
    ``table_uuid`` on ``branch`` (``None`` = main), in that branch's incarnation ``branch_identifier``: a UUIDv8 carrying
    122 bits of HMAC-SHA256 under ``key``.

    The incarnation is part of it because a deleted and recreated branch restarts its numbering, so ``(branch, version)``
    alone names two commits (pylance 12 records a fresh ``branch_identifier`` per create); the transaction is, because a
    restore hands a discarded commit's version number to the next commit.
    """
    return _keyed_uuid(key, (table_uuid, branch or "", branch_identifier or "", str(version), transaction_uuid))


def lifecycle_run_id(key: bytes, *, table_uuid: str, operation: str, announced_at: str) -> str:
    """The run id of the announcement that ``operation`` (a drop, a deregister, a declare, a register, a rename) changed
    ``table_uuid`` at ``announced_at``: the time its door fixed when it filed the announcement before the change, so the
    door's own announcement and one a finish sends for it are one run ([[LH-576]]). Keyed, as a commit's is, so no other
    writer can post under it first. The first field is a word no uuid spells, so no marker's id is a commit's or a move's.
    """
    return _keyed_uuid(key, ("lifecycle", table_uuid, operation, announced_at))


def _keyed_uuid(key: bytes, fields: tuple[str, ...]) -> str:
    """A UUIDv8 carrying 122 bits of HMAC-SHA256 under ``key`` over ``fields``, separated by a unit separator."""
    value = int.from_bytes(hmac.new(key, "\x1f".join(fields).encode(), hashlib.sha256).digest()[:16])
    return str(uuid.UUID(int=value, version=8))


class CommitIdKeyHolder:
    """The catalog's ``commit-id-key``, read under its own login to the store (``secrets``) and re-read until held, then
    every five minutes."""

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
        """Why the key is not held, for `/readyz`. Empty while held. Names no secret value."""
        return "" if self._key is not None else self._reason

    def key(self) -> bytes:
        """The key to derive under.

        Raises:
            SigningKeyUnavailableError: no key is held, so no announcement can carry its commit's id.
        """
        key = self._key
        if key is None:
            raise SigningKeyUnavailableError(f"the catalog cannot derive a commit's run id: {self._reason}")
        return key

    def resolve(self) -> bool:
        """Read the key once; answer whether one is held. Blocking: one store read.

        A key once held is kept, through a store outage and through a changed value alike: it is never rotated, and
        an id derived under another key would announce every unconfirmed commit a second time.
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
        """Resolve once now, then keep re-resolving on a loop of ``loops`` until :meth:`stop`, each read on ``loops``' own
        threads; an unresolved key fails no start."""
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
    """The derivation of a stack with no secret store: the empty key, always held."""

    ready: Final = True
    reason: Final = ""

    def key(self) -> bytes:
        return b""


type CommitIds = CommitIdKeyHolder | UnkeyedCommitIds


def make_commit_ids(secrets: SecretStore | None) -> CommitIds:
    """The key holder for a catalog that holds a session with its secret store (``secrets``), else the empty key."""
    return CommitIdKeyHolder(secrets) if secrets is not None else UnkeyedCommitIds()
