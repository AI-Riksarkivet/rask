"""Whether an object-store failure means the store did not answer, or that it is full.

An outage says nothing of the target. Read as absence it would answer 404 for a table that is there. Any other refusal, such
as denied access or a missing bucket, is no outage, because a retry meets it again.

Lance and pyarrow raise the same types for an outage and for bad data, so the message is all there is to read. The markers
below are their words as of pylance 14.0.3 and pyarrow 25.0.0; check them when either is upgraded. A 400 on a `HEAD` has no
body, so a `RequestTimeout` there cannot be told from another 400 and is not read as an outage. A 501 is a capability the
store lacks, which a retry meets again, so it is no outage either.
"""

import re

from lakehouse.storage.errors import no_answer


__all__ = ["reads_as_store_full", "reads_as_store_outage"]

# The markers come in four wordings: pylance's flattened error, the native namespace backend's Debug form and its plain one
# (pylance 15.0.0, where it makes or describes a table version), and pyarrow's.
#: An object-store failure, as opposed to one of Lance's own.
_IO_MARKERS = ("LanceError(IO)", "IO { source: Generic {", "Generic S3 error: ", "AWS Error ")
#: No whole response arrived.
_TRANSPORT_MARKERS = ("error sending request", "request or response body error", "inner: Http(HttpError", "AWS Error NETWORK_CONNECTION")
#: The store answered with a server error other than a 501, by the status each library quotes.
_SERVER_ERROR_STATUS = re.compile(r"(?:non-2xx status code: |inner: Status \{ status: |\(HTTP status )5(?!01)")
#: The store answered with a server error, by pyarrow's names for them.
_SERVER_ERROR_MARKERS = ("AWS Error INTERNAL_FAILURE", "AWS Error SERVICE_UNAVAILABLE", "AWS Error SLOW_DOWN")
#: The store answered with its rate limit.
_THROTTLED_MARKERS = ("non-2xx status code: 429", "inner: Status { status: 429", "(HTTP status 429)")
#: The store gave up on a request it had not finished receiving, which it answers as a 400.
_TIMED_OUT_MARKERS = ("<Code>RequestTimeout</Code>", "AWS Error REQUEST_TIMEOUT")
_NO_ANSWER_MARKERS = _TRANSPORT_MARKERS + _SERVER_ERROR_MARKERS + _THROTTLED_MARKERS + _TIMED_OUT_MARKERS


#: RustFS 1.0.3's words for a write past its bucket's quota, a 400 `InvalidRequest`. Another store's words are added here.
_QUOTA_MARKERS = ("Bucket quota exceeded",)


def reads_as_store_full(exc: BaseException) -> bool:
    """Whether `exc`, or a cause beneath it, is the store refusing a write because its bucket is at its quota."""
    if any(marker in str(exc) for marker in _QUOTA_MARKERS):
        return True
    return exc.__cause__ is not None and reads_as_store_full(exc.__cause__)


def reads_as_store_outage(exc: BaseException) -> bool:
    """Whether `exc`, or a cause beneath it, is the store failing to answer; `False` for anything not recognised."""
    message = str(exc)
    no_answer_told = any(marker in message for marker in _NO_ANSWER_MARKERS) or _SERVER_ERROR_STATUS.search(message) is not None
    if no_answer_told and any(marker in message for marker in _IO_MARKERS):
        return True
    if no_answer(exc):
        return True
    return exc.__cause__ is not None and reads_as_store_outage(exc.__cause__)
