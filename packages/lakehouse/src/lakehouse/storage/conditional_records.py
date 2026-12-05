"""Conditional create and replace of JSON records on the object store: the STORE arbitrates, never a prior read.

The records still kept under a control root (a commit's records and turns, a table's file identities, its history
fences) are written here, because a write that read "absent" or "unchanged" first could be overtaken between the read
and the write. The store honors put-if-not-exists (``tests/e2e-py/test_object_store_cas_e2e.py`` drives
``If-None-Match: *`` against RustFS with contended writers; it is the primitive Lance's own manifest commits stand on).

- A create (:func:`create_json`) is ``put_object(..., IfNoneMatch="*")`` on an ``s3://`` root, which the store refuses
  with 412 ``PreconditionFailed`` when the key exists, and ``open(path, "xb")`` (``O_CREAT|O_EXCL``) on a local root. A
  refused create raises :class:`RecordExistsError`; the caller decides what a lost race means. pyarrow's
  ``S3FileSystem`` cannot express a conditional PUT, which is why these writes go through an S3 client.
- A replace (:func:`replace_json`) is conditioned on the ETag the caller read (:func:`read_json`, :func:`read_json_at`)
  and raises :class:`RecordChangedError` when another write landed since, so a stale record never lands on a fresh one.
"""

import fcntl
import hashlib
import json
import logging
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import pyarrow.fs as pafs
from pydantic import BaseModel, ConfigDict

from lakehouse.storage.errors import ObjectNotFoundError, PreconditionFailedError, WriteConflictError, store_call
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import s3_object


log = logging.getLogger(__name__)


class RecordExistsError(Exception):
    """Raised when a create is refused because the key already exists: the STORE said so, not a possibly-stale read.

    No ``OSError``, so no ``except OSError`` written around a store call reads a lost race as an outage.
    """


def create_json(root_uri: str, storage_options: StorageOptions, key: str, *, record: dict[str, Any]) -> None:
    """Write ``record`` as JSON at ``<root_uri>/<key>`` iff the key does not exist.

    Every OTHER failure (auth, throttling, outage) surfaces as itself: laundering an outage into "already exists"
    would turn a 503 into a silent 409. So does a write the store answers 409 for (``WriteConflictError``): another
    write of the key was in flight, which may yet fail, so the key is not known to exist.

    Raises:
        RecordExistsError: The key is already present (the lost-race signal).
        StorageError: The store refused the write, or did not answer it.
    """
    body = json.dumps(record).encode("utf-8")

    if on_s3(root_uri):
        bucket, full_key = s3_object(root_uri, key)
        try:
            with store_call(f"creating {bucket}/{full_key}"):
                object_client(storage_options).put_object(Bucket=bucket, Key=full_key, Body=body, IfNoneMatch="*")
        except PreconditionFailedError as exc:
            raise RecordExistsError(f"record {key!r} already exists under {root_uri!r}") from exc
        return

    fs, path = pafs.FileSystem.from_uri(root_uri)
    if not isinstance(fs, pafs.LocalFileSystem):
        # No third backend exists today (s3:// or local). Failing loud beats a check-then-write
        # emulation that would silently re-introduce the race this module exists to close.
        raise NotImplementedError(f"conditional create is not supported for root {root_uri!r} ({type(fs).__name__})")
    target = os.path.join(path.rstrip("/"), key)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    # Written aside, then LINKED into place: `link` fails when the target exists, so the OS still arbitrates
    # exactly one winner, and the record appears whole. An `O_EXCL` open followed by a write let a reader
    # that lost the create read the empty file in between (measured: JSONDecodeError in 1 of ~6 runs of
    # eight concurrent claims, [[LH-204]]); an S3 PUT is atomic and has no such window.
    staged = f"{target}.{os.getpid()}.{os.urandom(8).hex()}.tmp"
    with open(staged, "xb") as fh:
        fh.write(body)
    try:
        os.link(staged, target)
    except FileExistsError as exc:
        raise RecordExistsError(f"record {key!r} already exists under {root_uri!r}") from exc
    finally:
        os.unlink(staged)


class RecordChangedError(Exception):
    """Raised when a conditional replace is refused because the record moved between the read and the write."""


class Stored(BaseModel):
    """A record as the store holds it: its body, and the ETag a write acting on it must still match."""

    model_config = ConfigDict(frozen=True)

    record: dict[str, Any]
    etag: str
    #: When it was last written, as the store stamped it (an S3 object's ``LastModified``, a local file's mtime): the
    #: store's clock, read with the ETag from one answer, so an age judged on it is the age of the bytes that ETag names.
    modified: datetime


class StoreRead(BaseModel):
    """What one read found at a key (the stored record, or none) and the store's own clock at that read."""

    model_config = ConfigDict(frozen=True)

    stored: Stored | None
    #: The store's clock when it answered: an S3 response's ``Date`` (RFC 9110 §6.6.1 has every origin server with a
    #: clock send one, on a 404 too), the local clock on a local root. A lease is stamped and judged on this clock alone,
    #: so no two pods' clocks are ever compared.
    at: datetime


def store_clock(response: Mapping[str, Any]) -> datetime:
    """The ``Date`` an S3 response carries; the local clock, logged, for a store that sends none."""
    header = response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get("date")
    if header:
        return parsedate_to_datetime(header).astimezone(UTC)
    log.warning("store_answered_no_date", extra={"reason": "this pod's clock stands in for the store's, which sent no Date"})
    return datetime.now(UTC)


def read_json_at(root_uri: str, storage_options: StorageOptions, key: str) -> StoreRead:
    """The record at ``key`` with its ETag, or none, and the store's clock at the read: what a lease is timed by.

    The ETag is the concurrency token :func:`replace_json` writes back under. On S3 it is the store's
    own; on a local root it is a content hash, which has the same meaning ("the bytes I read") and
    the same failure behaviour, without needing the filesystem to invent one.

    Raises:
        StorageError: The store refused the read, or did not answer it.
        ValueError: The stored body is not JSON.
    """
    if on_s3(root_uri):
        bucket, full_key = s3_object(root_uri, key)
        try:
            with store_call(f"reading {bucket}/{full_key}"):
                got = object_client(storage_options).get_object(Bucket=bucket, Key=full_key)
                raw = got["Body"].read()
        except ObjectNotFoundError as exc:
            return StoreRead(stored=None, at=store_clock(exc.response))
        body = json.loads(raw.decode("utf-8"))
        return StoreRead(stored=Stored(record=body, etag=str(got["ETag"]).strip('"'), modified=got["LastModified"]), at=store_clock(got))

    fs, path = pafs.FileSystem.from_uri(root_uri)
    if not isinstance(fs, pafs.LocalFileSystem):
        raise NotImplementedError(f"conditional read is not supported for root {root_uri!r} ({type(fs).__name__})")
    target = os.path.join(path.rstrip("/"), key)
    try:
        with open(target, "rb") as fh:
            # Shared against the conditional replace's exclusive lock, which truncates before it writes.
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
            try:
                raw = fh.read()
                modified = datetime.fromtimestamp(os.fstat(fh.fileno()).st_mtime, UTC)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except FileNotFoundError:
        return StoreRead(stored=None, at=datetime.now(UTC))
    stored = Stored(record=json.loads(raw.decode("utf-8")), etag=hashlib.sha256(raw).hexdigest(), modified=modified)
    return StoreRead(stored=stored, at=datetime.now(UTC))


def read_json(root_uri: str, storage_options: StorageOptions, key: str) -> tuple[dict[str, Any], str] | None:
    """The record at ``key`` and its ETag, or ``None`` when absent (:func:`read_json_at`, for a reader that needs no clock)."""
    stored = read_json_at(root_uri, storage_options, key).stored
    return None if stored is None else (stored.record, stored.etag)


def replace_json(root_uri: str, storage_options: StorageOptions, key: str, *, record: dict[str, Any], etag: str) -> None:
    """Overwrite ``key`` with ``record`` iff the record there is still the one read with ``etag``, once and never retried.

    For a writer that judged the record at an EARLIER read and must act on that judgement or not at all (a door
    acting on the claim it resolved when the request reached it, ADR 0173 §7): ``record`` is computed from the read
    whose ``etag`` it names, so a write landing since that read refuses this one rather than being re-judged.

    Raises:
        RecordChangedError: The record changed since that read.
        StorageError: The store refused the write, or did not answer it.
    """
    _replace_json(root_uri, storage_options, key, record=record, etag=etag)


def _replace_json(root_uri: str, storage_options: StorageOptions, key: str, *, record: dict[str, Any], etag: str) -> None:
    """Overwrite ``key`` iff its current ETag is ``etag``. Raises :class:`RecordChangedError` if not.

    Private because the read and the write must not be separable by a caller: handing out a bare
    conditional put invites the read to drift from the write. Go through :func:`replace_json` with the ETag of the read
    the record was computed from.
    """
    body = json.dumps(record).encode("utf-8")

    if on_s3(root_uri):
        _replace_s3_json(root_uri, storage_options, key, body=body, etag=etag)
        return

    _replace_local_json(root_uri, key, body=body, etag=etag)


def _replace_s3_json(root_uri: str, storage_options: StorageOptions, key: str, *, body: bytes, etag: str) -> None:
    """Put ``body`` at ``key`` under the S3 root iff its ETag is ``etag``; ``RecordChangedError`` where it changed."""
    bucket, full_key = s3_object(root_uri, key)
    try:
        with store_call(f"replacing {bucket}/{full_key}"):
            object_client(storage_options).put_object(Bucket=bucket, Key=full_key, Body=body, IfMatch=etag)
    except (PreconditionFailedError, WriteConflictError, ObjectNotFoundError) as exc:
        # A record deleted since the read answers 404 NoSuchKey, not 412 (measured on moto 5: a PutObject naming
        # If-Match on a deleted key): it changed under the writer as surely as one written over. So did one another
        # write was in flight for (409): whichever of the two the store settles, the ETag this write named is not it.
        raise RecordChangedError(f"record {key!r} changed under {root_uri!r}") from exc


def _replace_local_json(root_uri: str, key: str, *, body: bytes, etag: str) -> None:
    """Write ``body`` at ``key`` under the local root iff it hashes to ``etag``; ``RecordChangedError`` where it changed."""
    fs, path = pafs.FileSystem.from_uri(root_uri)
    if not isinstance(fs, pafs.LocalFileSystem):
        raise NotImplementedError(f"conditional replace is not supported for root {root_uri!r} ({type(fs).__name__})")
    target = os.path.join(path.rstrip("/"), key)
    try:
        handle = open(target, "r+b")  # noqa: SIM115 — closed by the `with` below, which the lock needs open first
    except FileNotFoundError as exc:
        # Deleted since the read, as on S3: the replace never puts a record back where none stands.
        raise RecordChangedError(f"record {key!r} changed under {root_uri!r}") from exc
    # An exclusive lock across the compare AND the swap. A bare re-read-then-write would leave the
    # same window this function exists to close, only narrower — and a narrower race is the kind that
    # survives testing and fails in production. `flock` serializes cooperating writers on one host,
    # which is exactly the scope of a local root (dev + the unit suite); s3:// is the multi-replica
    # path and it has the store's own precondition above.
    with handle as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            if hashlib.sha256(fh.read()).hexdigest() != etag:
                raise RecordChangedError(f"record {key!r} changed under {root_uri!r}")
            fh.seek(0)
            fh.truncate()
            fh.write(body)
            # Flushed under the lock: a buffered write otherwise reaches the file when the `with` closes it, after
            # the unlock, and a reader taking the shared lock in between reads the truncated, empty record (measured:
            # JSONDecodeError in 8 of 30 runs of eight concurrent renames handing one location's claim over, [[LH-519]]).
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


__all__ = [
    "RecordChangedError",
    "RecordExistsError",
    "StoreRead",
    "Stored",
    "create_json",
    "read_json",
    "read_json_at",
    "replace_json",
    "store_clock",
]
