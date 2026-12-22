"""Lists, reads and deletes objects by their keys, on S3 or under a local directory.

S3 is reached with boto3 and never with pyarrow, which writes a marker object for the parent directory after a delete
(25.0.0). Maintenance's credentials do not allow that write.

Every URI here is taken literally. For a table's location, whose key may be percent-encoded, pass what
`lakehouse.table_paths.store_place` returns.
"""

import hashlib
import logging
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Final

import pyarrow.fs as pafs
from pydantic import BaseModel, ConfigDict

from lakehouse.storage.client import MAX_POOL_CONNECTIONS, S3Client
from lakehouse.storage.errors import ObjectNotFoundError, StoreRefusedError, StoreUnansweredError, store_call, unanswered_code
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import s3_listing, s3_object


if TYPE_CHECKING:
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef


#: The most keys that one S3 DeleteObjects request takes.
DELETE_BATCH: Final = 1000

_IDENTITY_READS: Final = MAX_POOL_CONNECTIONS

_HASH_CHUNK: Final = 1 << 20

#: The logger with one line for each object deleted here. Lance logs its own deletes under `lance::events::file_audit`,
#: and these lines have the same form, so that one search for `file_audit` finds both. The path here starts with the
#: bucket, while Lance's is the key alone.
FILE_AUDIT_LOGGER: Final = "lakehouse.file_audit"
_file_audit = logging.getLogger(FILE_AUDIT_LOGGER)
log = logging.getLogger(__name__)

#: The directories of a Lance table, and what Lance calls the files in each in its audit lines.
_LAYOUT_KINDS: Final = (("_versions", "manifest"), ("_indices", "index"), ("_deletions", "deletion"), ("_transactions", "transaction"), ("data", "data"))


class StoredObject(BaseModel):
    """An object as a listing returned it."""

    model_config = ConfigDict(frozen=True)

    #: `<bucket>/<key>` on S3, or an absolute local path.
    path: str
    size: int
    modified: datetime


def list_under(uri: str, storage_options: StorageOptions) -> list[StoredObject]:
    """Every object beneath a URI, at any depth. The list is empty where nothing is there.

    Raises:
        StorageError: The store refused the listing, or did not answer it.
    """
    return list(iter_under(uri, storage_options))


def iter_under(uri: str, storage_options: StorageOptions) -> Iterator[StoredObject]:
    """The same as `list_under`, but on S3 each page of a thousand objects is requested only when it is needed.

    Raises:
        StorageError: The store refused a page of the listing, or did not answer it.
    """
    if on_s3(uri):
        bucket, pages = _s3_pages(uri, storage_options)
        for page in pages:
            yield from _on_page(bucket, page)
        return
    fs, base = fs_and_base(uri, storage_options)
    for info in fs.get_file_info(pafs.FileSelector(base.rstrip("/"), recursive=True, allow_not_found=True)):
        if info.type == pafs.FileType.File and info.mtime is not None:
            yield StoredObject(path=info.path, size=int(info.size or 0), modified=info.mtime if info.mtime.tzinfo else info.mtime.replace(tzinfo=UTC))


class StoreListing(BaseModel):
    """A listing, and when it was made."""

    model_config = ConfigDict(frozen=True)

    objects: list[StoredObject]
    #: The time on the store's clock when the listing began.
    at: datetime


def list_under_at(uri: str, storage_options: StorageOptions) -> StoreListing:
    """The same as `list_under`, with the store's time.

    Compute an object's age from that time and never from the pod's clock, since the store set the object's own time
    (ADR 0179).

    Raises:
        StorageError: The store refused a page of the listing, or did not answer it.
    """
    if not on_s3(uri):
        at = datetime.now(UTC)
        return StoreListing(objects=list_under(uri, storage_options), at=at)
    bucket, pages = _s3_pages(uri, storage_options)
    # There is always a first page, also where nothing is listed.
    first = next(pages)
    return StoreListing(objects=[*_on_page(bucket, first), *(*_on_page(bucket, page) for page in pages)], at=_store_clock(first))


def _store_clock(response: Mapping[str, Any]) -> datetime:
    """The `Date` header of an S3 response, or the pod's own time, with a warning, where the store sent none."""
    header = response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get("date")
    if header:
        return parsedate_to_datetime(header).astimezone(UTC)
    log.warning("store_answered_no_date", extra={"reason": "this pod's clock stands in for the store's, which sent no Date"})
    return datetime.now(UTC)


def _s3_pages(uri: str, storage_options: StorageOptions) -> tuple[str, Iterator[Mapping[str, Any]]]:
    """The bucket of a URI, and the pages of a listing of everything beneath its key."""
    bucket, under = s3_listing(uri)
    doing = f"listing {uri}"
    with store_call(doing):
        pages = iter(object_client(storage_options).get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=under))
    return bucket, _answered_pages(doing, pages)


def _answered_pages(doing: str, pages: Iterator[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    """The same pages, with a failure of any page's request raised as a `StorageError`."""
    while True:
        with store_call(doing):
            page = next(pages, None)
        if page is None:
            return
        yield page


def _on_page(bucket: str, page: Mapping[str, Any]) -> Iterator[StoredObject]:
    for entry in page.get("Contents", []):
        yield StoredObject(path=f"{bucket}/{entry['Key']}", size=int(entry.get("Size", 0)), modified=entry["LastModified"])


class ObjectIdentity(BaseModel):
    """What tells whether an object still has the same content."""

    model_config = ConfigDict(frozen=True)

    #: The ETag on S3, without quotes, or the SHA-256 of a local file.
    etag: str
    size: int


def identities(uri: str, storage_options: StorageOptions, keys: Sequence[str]) -> dict[str, ObjectIdentity]:
    """The objects at `<uri>/<key>`, by key. One that does not exist is left out.

    This makes one request for each key. Use `listed_identities` for many keys.

    Raises:
        StorageError: The store refused a read, or did not answer it.
    """
    if not keys:
        return {}
    read = _s3_identity(uri, storage_options) if on_s3(uri) else _local_identity(uri, storage_options)
    with ThreadPoolExecutor(max_workers=min(_IDENTITY_READS, len(keys))) as pool:
        found = list(pool.map(read, keys))
    return {key: identity for key, identity in zip(keys, found, strict=True) if identity is not None}


def listed_identities(uri: str, storage_options: StorageOptions, keys: Sequence[str]) -> dict[str, ObjectIdentity]:
    """The same as `identities`, but read from one listing of everything under `uri`: a request for each 1,000 objects.

    Raises:
        StorageError: The store refused the listing, or did not answer it.
    """
    if not keys:
        return {}
    if not on_s3(uri):
        return identities(uri, storage_options, keys)
    bucket, under = s3_listing(uri)
    wanted = set(keys)
    found: dict[str, ObjectIdentity] = {}
    with store_call(f"listing {bucket}/{under}"):
        for page in object_client(storage_options).get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=under):
            found.update(_listed_on_page(page, under=under, wanted=wanted))
    return found


def _listed_on_page(page: Mapping[str, Any], *, under: str, wanted: set[str]) -> dict[str, ObjectIdentity]:
    """The wanted objects on one page of a listing, by their key below `under`."""
    found: dict[str, ObjectIdentity] = {}
    for entry in page.get("Contents", []):
        if (key := str(entry["Key"]).removeprefix(under)) in wanted:
            found[key] = ObjectIdentity(etag=str(entry["ETag"]).strip('"'), size=int(entry.get("Size", 0)))
    return found


def _s3_identity(uri: str, storage_options: StorageOptions) -> Callable[[str], ObjectIdentity | None]:
    client = object_client(storage_options)

    def read(key: str) -> ObjectIdentity | None:
        bucket, full_key = s3_object(uri, key)
        try:
            with store_call(f"reading {bucket}/{full_key}"):
                head = client.head_object(Bucket=bucket, Key=full_key)
        except ObjectNotFoundError:
            return None
        return ObjectIdentity(etag=str(head["ETag"]).strip('"'), size=int(head["ContentLength"]))

    return read


def _local_identity(uri: str, storage_options: StorageOptions) -> Callable[[str], ObjectIdentity | None]:
    fs, base = fs_and_base(uri, storage_options)

    def read(key: str) -> ObjectIdentity | None:
        digest, size = hashlib.sha256(), 0
        try:
            with fs.open_input_stream(f"{base}/{key}") as stream:
                while chunk := stream.read(_HASH_CHUNK):
                    digest.update(chunk)
                    size += len(chunk)
        except FileNotFoundError:
            return None
        return ObjectIdentity(etag=digest.hexdigest(), size=size)

    return read


def _file_kind(path: str) -> str:
    """What kind of file of a Lance table this is, by its directory, or `object` for anything else."""
    directories = path.split("/")[:-1]
    for directory, kind in _LAYOUT_KINDS:
        if directory in directories:
            return kind
    return "object"


def delete_objects(uri: str, storage_options: StorageOptions, paths: list[str]) -> None:
    """Delete objects by their store paths, which may be in several buckets, and log each one deleted.

    A path that does not exist is no error, though on S3 it is logged as deleted. What was deleted before a failure
    stays deleted and is logged.

    Args:
        uri: Any URI in the same store. It only tells S3 from a local directory.
        storage_options: The store's options.
        paths: Paths as `StoredObject.path` has them.

    Raises:
        StorageError: The store refused a delete, or did not answer it.
    """
    if not paths:
        return
    if not on_s3(uri):
        _delete_local(uri, storage_options, paths)
        return
    client = object_client(storage_options)
    by_bucket: dict[str, list[str]] = {}
    for path in paths:
        bucket, _, key = path.partition("/")
        by_bucket.setdefault(bucket, []).append(key)
    for bucket, keys in by_bucket.items():
        for start in range(0, len(keys), DELETE_BATCH):
            _delete_batch(client, bucket, [{"Key": key} for key in keys[start : start + DELETE_BATCH]])


def delete_every_version(bucket: str, storage_options: StorageOptions, *, before_each_delete: Callable[[], None]) -> int:
    """Delete everything in a bucket, with every version and delete marker, and return the number of versions deleted.

    `before_each_delete` is called before each request, which deletes up to a thousand. It can stop the delete by
    raising.

    Raises:
        StorageError: The store refused a page of the listing or a delete, or did not answer it.
    """
    client = object_client(storage_options)
    doing = f"listing every version in {bucket}"
    with store_call(doing):
        listing = iter(client.get_paginator("list_object_versions").paginate(Bucket=bucket, PaginationConfig={"PageSize": DELETE_BATCH}))
    pages = _answered_pages(doing, listing)
    removed = 0
    page = next(pages, None)
    while page is not None:
        # Read the next page before deleting this one. It continues from this page's last version, and S3 does not say
        # what happens where that version is gone.
        following = next(pages, None)
        versions = page.get("Versions", [])
        if held := [*versions, *page.get("DeleteMarkers", [])]:
            before_each_delete()
            _delete_batch(client, bucket, [{"Key": entry["Key"], "VersionId": entry["VersionId"]} for entry in held])
        removed += len(versions)
        page = following
    return removed


def _delete_local(uri: str, storage_options: StorageOptions, paths: list[str]) -> None:
    """Delete the local files that exist, and log each."""
    fs, _ = fs_and_base(uri, storage_options)
    for path in paths:
        with suppress(FileNotFoundError):
            fs.delete_file(path)
            _record_deleted(path)


def _delete_batch(client: S3Client, bucket: str, objects: list[ObjectIdentifierTypeDef]) -> None:
    """Send one DeleteObjects request, and log the keys that were deleted, also where others failed.

    Raises:
        StoreUnansweredError: The store did not answer, or did not get to some of the keys. A retry may succeed.
        StorageError: The store refused the request, or some of the keys (`StoreRefusedError`).
    """
    doing = f"deleting {len(objects)} key(s) in {bucket}"
    with store_call(doing):
        answered = client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
    failed = answered.get("Errors") or []
    failed_keys = {str(error.get("Key")) for error in failed}
    for deleted in objects:
        if deleted["Key"] not in failed_keys:
            _record_deleted(f"{bucket}/{deleted['Key']}")
    if not failed:
        return
    message = f"{doing}: the store failed {len(failed)} of them: {failed[:3]}"
    if any(unanswered_code(str(error.get("Code"))) for error in failed):
        raise StoreUnansweredError(message, response=answered)
    raise StoreRefusedError(message, response=answered)


@contextmanager
def recording_removed_transactions(ref_root: str, storage_options: StorageOptions) -> Generator[None]:
    """Log the transaction files that disappear from a ref while the block runs a Lance cleanup, also one that fails.

    Lance logs every other file that its cleanup deletes, but not these (pylance 13.0.0).

    Raises:
        StorageError: The files could not be listed before the cleanup, which then did not run.
    """
    directory = f"{ref_root.rstrip('/')}/_transactions"
    before = _paths_under(directory, storage_options)
    try:
        yield
    finally:
        _record_gone(directory, storage_options, before)


def _record_gone(directory: str, storage_options: StorageOptions, before: set[str]) -> None:
    """Log the paths that are no longer in the directory. Where it cannot be listed, only that is logged."""
    try:
        after = _paths_under(directory, storage_options)
    except OSError:
        log.exception("file_audit_transactions_unrecorded", extra={"directory": directory, "listed_before": len(before)})
        return
    for path in sorted(before - after):
        _record_deleted(path)


def _paths_under(uri: str, storage_options: StorageOptions) -> set[str]:
    """The store path of every object beneath a URI."""
    return {stored.path for stored in iter_under(uri, storage_options)}


def _record_deleted(path: str) -> None:
    """Log one deleted object, in the form of Lance's own line."""
    kind = _file_kind(path)
    _file_audit.info(
        f'target="{FILE_AUDIT_LOGGER}" mode="delete" type="{kind}" path="{path}"',
        extra={"file_audit.mode": "delete", "file_audit.type": kind, "file_audit.path": path},
    )


__all__ = [
    "DELETE_BATCH",
    "FILE_AUDIT_LOGGER",
    "ObjectIdentity",
    "StoreListing",
    "StoredObject",
    "delete_every_version",
    "delete_objects",
    "identities",
    "iter_under",
    "list_under",
    "list_under_at",
    "listed_identities",
    "recording_removed_transactions",
]
