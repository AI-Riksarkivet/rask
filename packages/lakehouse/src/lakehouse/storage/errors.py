"""The object store's failures as one family of errors, so no caller reads a botocore exception.

Wrap the store call alone in `store_call`, so only the store's failures are mapped:

    with store_call(f"reading {bucket}/{key}"):
        resp = client.head_object(Bucket=bucket, Key=key)
"""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from http import HTTPStatus
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as NoConnectionError


__all__ = [
    "BucketExistsError",
    "BucketNotFoundError",
    "MissingStoreCredentialError",
    "ObjectNotFoundError",
    "PreconditionFailedError",
    "StorageError",
    "StoreRefusedError",
    "StoreUnansweredError",
    "WriteConflictError",
    "no_answer",
    "store_call",
    "unanswered_code",
]

_BUCKET_MISSING = frozenset({"NoSuchBucket"})
_BUCKET_EXISTS = frozenset({"BucketAlreadyOwnedByYou", "BucketAlreadyExists"})
_BUCKET_NOT_EMPTY = frozenset({"BucketNotEmpty"})
#: The last two are what a `HEAD` is refused with, whose answer has no body to carry a code.
_KEY_MISSING = frozenset({"NoSuchKey", "404", "NotFound"})
_CONDITION_FAILED = frozenset({"PreconditionFailed"})
_WRITE_IN_FLIGHT = frozenset({"ConditionalRequestConflict"})
#: The codes by which S3 says it did not get to what was asked, under any status: it answers `RequestTimeout` as a 400.
_UNANSWERED = frozenset({"InternalError", "SlowDown", "ServiceUnavailable", "RequestTimeout"})


class StorageError(OSError):
    """Raised when the object store failed a call; `response` is its answer, empty when it gave none.

    It is an `OSError`, as pyarrow and Lance raise for the same failures.
    """

    def __init__(self, message: str, *, response: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.response: Mapping[str, Any] = response or {}


class ObjectNotFoundError(StorageError, FileNotFoundError):
    """Raised when the store holds no object at the key a call named."""


class BucketNotFoundError(StorageError):
    """Raised when the bucket a call named does not exist."""


class BucketExistsError(StorageError):
    """Raised when a create met a bucket of that name, which may belong to another account."""


class PreconditionFailedError(StorageError):
    """Raised when the store refused a conditional write because its condition did not hold (412)."""


class WriteConflictError(StorageError):
    """Raised when a write met another write of the same key in flight (409).

    It says nothing of what the key holds; read the key to learn what the store settled on.
    """


class StoreRefusedError(StorageError):
    """Raised when the store answered with a refusal that a retry would meet again."""


class StoreUnansweredError(StorageError):
    """Raised when the store did not answer a call, as `no_answer` reads it."""


class MissingStoreCredentialError(Exception):
    """Raised when a store client is asked for without a whole key pair to sign with.

    botocore and pyarrow would fill a missing half from their default chain and sign as a credential nobody scoped. It is no
    `OSError`, so that no caller handles it as the store's refusal. The message names the missing parts, never a value.
    """


def no_answer(exc: BaseException) -> bool:
    """Whether `exc` says the store did not answer: no response, a 5xx, a 429, or a code of `unanswered_code`.

    A 501 is an answer: the store lacks what was asked, and no retry changes that.
    """
    if isinstance(exc, StoreUnansweredError | NoConnectionError | HTTPClientError):
        return True
    if not isinstance(exc, ClientError):
        return False
    return _unanswered(exc.response)


def unanswered_code(code: str) -> bool:
    """Whether the S3 error `code` says the store did not get to what was asked.

    Use it for an answer with a code and no status, as each key's error in a batch delete; `no_answer` reads a whole one.
    """
    return code in _UNANSWERED


def _status(response: Mapping[str, Any]) -> int:
    return int(response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)


def _code(response: Mapping[str, Any]) -> str:
    return str(response.get("Error", {}).get("Code", ""))


def _unanswered(response: Mapping[str, Any]) -> bool:
    status = _status(response)
    by_status = status == HTTPStatus.TOO_MANY_REQUESTS or (status >= HTTPStatus.INTERNAL_SERVER_ERROR and status != HTTPStatus.NOT_IMPLEMENTED)
    return by_status or unanswered_code(_code(response))


def _answered(response: Mapping[str, Any], doing: str) -> StorageError:
    """The error for the store's `response` to the call `doing`."""
    code, status = _code(response), _status(response)
    if code in _BUCKET_MISSING:
        return BucketNotFoundError(f"{doing}: the bucket does not exist", response=response)
    if code in _BUCKET_EXISTS:
        return BucketExistsError(f"{doing}: a bucket of that name is there", response=response)
    if code in _KEY_MISSING or status == HTTPStatus.NOT_FOUND:
        return ObjectNotFoundError(f"{doing}: no such object", response=response)
    if code in _CONDITION_FAILED or status == HTTPStatus.PRECONDITION_FAILED:
        return PreconditionFailedError(f"{doing}: the store's condition did not hold", response=response)
    # A store may name a conflict by a code of its own, so any other 409 is read as one.
    if code in _WRITE_IN_FLIGHT or (status == HTTPStatus.CONFLICT and code not in _BUCKET_NOT_EMPTY):
        return WriteConflictError(f"{doing}: another write of the key was in flight", response=response)
    if _unanswered(response):
        return StoreUnansweredError(f"{doing}: the store answered {status} {code}", response=response)
    return StoreRefusedError(f"{doing}: the store refused it, {status} {code}", response=response)


@contextmanager
def store_call(doing: str) -> Generator[None]:
    """Raise the S3 client's failures inside the block as the `StorageError` family.

    A failure of the call itself, such as a parameter the client refuses, passes through unchanged, so that no caller handles
    a defect as the store's refusal.

    Args:
        doing: What the call was for, such as `"reading <bucket>/<key>"`, for the message.

    Raises:
        StorageError: The store answered with a failure, or did not answer. The client's own exception is the `__cause__`.
    """
    try:
        yield
    except ClientError as exc:
        raise _answered(exc.response, doing) from exc
    except BotoCoreError as exc:
        if not no_answer(exc):
            raise
        raise StoreUnansweredError(f"{doing}: the store did not answer: {exc}") from exc
