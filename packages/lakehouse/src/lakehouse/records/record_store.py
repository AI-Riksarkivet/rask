"""The unconditional half of a control-root record: one JSON document per key, written, read and deleted.

The records about a table's commits keep it (:mod:`lakehouse.records.commit_records`,
:mod:`lakehouse.records.file_identities`, and the turns and fences that key their records by :func:`record_key`); every
governance record is a row of the catalog's database (ADR 0230). A record a caller addresses by object is keyed by a hash
of ``kind:canonical_id``, because ids are user-shaped and contain ``$``.

**The key bytes are a persistence contract.** Records already written to control roots are addressed by these digests:
24 hex characters of ``sha256("<kind>:<canonical_id>")``, under ``<prefix>/<kind>-<digest>.json``. Changing it orphans
every stored record; ``packages/lakehouse/tests/test_lakehouse_kernel_drain.py`` pins the shape.

**Not the conditional seam.** :mod:`lakehouse.storage.conditional_records` arbitrates contended writes through the store
(put-if-not-exists, ETag-guarded read-modify-write) on caller-supplied plain keys; reach for that where a lost race would
corrupt a record. This module is the overwrite-is-idempotent set, the absent-or-malformed-reads-as-``None`` get, and the
delete.

Every function is blocking IO: callers run it on a thread.
"""

import hashlib
import json
import logging
from typing import Any

from lakehouse.storage import stored_objects
from lakehouse.storage.errors import store_call
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import s3_object


__all__ = [
    "UnreadableRecordError",
    "delete_record",
    "get_record",
    "put_record",
    "read_record",
    "record_key",
    "record_name",
]


log = logging.getLogger(__name__)


class UnreadableRecordError(ValueError):
    """Raised when a record is stored and cannot be read as one: what it decides is unknown, so it is never read as absent."""


def record_name(kind: str, canonical_id: str) -> str:
    """The file name every registry keeps the object's record under, ``<kind>-<digest>.json``: the id is user-shaped
    (contains ``$``), so it is hashed.

    ``kind`` travels in BOTH the digest and the name: in the digest so two kinds can share a canonical id without
    colliding, in the name so an operator reading the bucket can tell what a record is about without decoding it.
    """
    digest = hashlib.sha256(f"{kind}:{canonical_id}".encode()).hexdigest()[:24]
    return f"{kind}-{digest}.json"


def record_key(prefix: str, kind: str, canonical_id: str) -> str:
    """The collision-free key of the object's record under the registry ``prefix`` (:func:`record_name`)."""
    return f"{prefix}/{record_name(kind, canonical_id)}"


def put_record(control_root: str, storage_options: StorageOptions, key: str, *, record: dict[str, Any]) -> None:
    """Write one record — an overwrite, so every registry's set is idempotent.

    On S3 by its key alone, through the object client: pyarrow's ``create_dir`` puts every parent of the key as a
    directory marker (measured on pyarrow 25.0.0: one for each parent prefix of a nested key, ``<prefix>/`` and
    ``<prefix>/<uuid>/``), a write outside what a writer granted its own records' keys may make ([[XC-084]]).

    Raises:
        OSError: The store refused the write or did not answer it (on S3 a :class:`~lakehouse.storage.errors.StorageError`).
    """
    body = json.dumps(record).encode()
    if on_s3(control_root):
        bucket, object_key = s3_object(control_root, key)
        with store_call(f"writing {bucket}/{object_key}"):
            object_client(storage_options).put_object(Bucket=bucket, Key=object_key, Body=body)
        return
    fs, base = fs_and_base(control_root, storage_options)
    path = f"{base}/{key}"
    fs.create_dir(path.rsplit("/", 1)[0], recursive=True)
    with fs.open_output_stream(path) as stream:
        stream.write(body)


def get_record(control_root: str, storage_options: StorageOptions, key: str, *, event: str) -> dict[str, Any] | None:
    """One record, or ``None`` when it is absent, is not JSON, or is not a JSON object.

    A malformed record reads as ABSENT rather than propagating: every caller of a registry treats
    ``None`` as "no record was set", and handing back a list or a string instead makes the fault surface
    somewhere that cannot name it. A store OUTAGE is not this case — it surfaces as an exception from
    pyarrow and is deliberately left to propagate. A caller making a DESTRUCTIVE decision reads through
    :func:`read_record` instead, which raises on a record it cannot read.
    """
    try:
        stored = _stored(control_root, storage_options, key)
        loaded = None if stored is None else json.loads(stored)
    except ValueError:
        # Not text, or not JSON: `_stored` and the parse both say so as a `ValueError`. An outage is an `OSError`.
        stored, loaded = "", None
    if stored is None:
        return None
    if not isinstance(loaded, dict):
        log.warning(f"{event}_malformed", extra={"key": key})
        return None
    return loaded


def read_record(control_root: str, storage_options: StorageOptions, key: str) -> dict[str, Any] | None:
    """One record, or ``None`` when it is absent; one that is not a JSON object RAISES, for a caller that decides on it.

    Raises:
        ValueError: The stored record is not JSON, or not a JSON object.
        OSError: The store failed the read.
    """
    stored = _stored(control_root, storage_options, key)
    if stored is None:
        return None
    loaded = json.loads(stored)
    if not isinstance(loaded, dict):
        raise ValueError(f"the record at {key} is not a JSON object")
    return loaded


def _stored(control_root: str, storage_options: StorageOptions, key: str) -> str | None:
    """The text stored at ``key``, or ``None`` when nothing is: a body of ``null`` is a record that is filed, and only
    the text tells it from a key nothing is filed under.

    Raises:
        ValueError: What is stored is not text.
        OSError: The store failed the read.
    """
    fs, base = fs_and_base(control_root, storage_options)
    try:
        with fs.open_input_stream(f"{base}/{key}") as stream:
            return stream.readall().decode()
    except FileNotFoundError:
        return None


def delete_record(control_root: str, storage_options: StorageOptions, key: str) -> bool:
    """Remove one record; ``False`` when there was none (delete is idempotent). Writes nothing: maintenance may not write
    under several record prefixes, so a directory marker would be refused (:func:`stored_objects.delete_object`).

    Raises:
        OSError: The store refused the delete.
    """
    return stored_objects.delete_object(control_root, storage_options, key)
