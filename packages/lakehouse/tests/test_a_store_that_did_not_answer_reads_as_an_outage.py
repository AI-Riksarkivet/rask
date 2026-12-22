"""An object store that did not answer is told apart from one that refused, in the error of each client that reads it.

An outage is answered 503, which a caller retries. Each pyarrow message is pyarrow 25.0.0's own, and each native or
flattened one pylance 14.0.3's.
"""

import pytest
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ParamValidationError, ReadTimeoutError
from lance_namespace import InternalError

from lakehouse.storage.outage import reads_as_store_outage
from tests.store_answers import answered


_KEY = "When reading information for key 't/_versions/1.manifest' in bucket 'b': "
_LIST = "When listing objects under key 't/_versions/' in bucket 'b': "


@pytest.mark.parametrize(
    "message",
    [
        pytest.param(f"{_LIST}AWS Error SERVICE_UNAVAILABLE during ListObjectsV2 operation: Service is unable to handle request.", id="503"),
        pytest.param(f"{_LIST}AWS Error SLOW_DOWN during ListObjectsV2 operation: Please reduce your request rate.", id="slow-down"),
        pytest.param(f"{_LIST}AWS Error INTERNAL_FAILURE during ListObjectsV2 operation: We encountered an internal error.", id="500"),
        pytest.param(f"{_KEY}AWS Error NETWORK_CONNECTION during HeadObject operation: curlCode: 28, Timeout was reached", id="no-answer-within-the-bound"),
        pytest.param(f"{_LIST}AWS Error REQUEST_TIMEOUT during ListObjectsV2 operation: RequestTimeout", id="a-request-the-store-gave-up-receiving"),
    ],
)
def test_a_store_pyarrow_reports_as_not_answering_reads_as_an_outage(message: str) -> None:
    assert reads_as_store_outage(OSError(message))


def _native(source: str, status: int) -> InternalError:
    """The native backend's Debug form of a store's `status` to a connection that has opened its index."""
    return InternalError(
        f"Internal error: Failed to check dataset staleness: IO {{ source: {source} source: RetryError(RetryErrorImpl {{ method: HEAD, retries: 0, "
        f'inner: Status {{ status: {status}, body: Some("") }} }}) }} }}'
    )


def _flattened(status: str, code: str) -> OSError:
    """pylance's flattened form of a store's `status` to a fresh connection."""
    return OSError(
        "LanceError(IO): Generic S3 error: Error performing list request: Error performing GET http://store/b?list-type=2 in 757.36µs - "
        f"Server returned non-2xx status code: {status}: <Error><Code>{code}</Code></Error>"
    )


@pytest.mark.parametrize(
    ("failure", "outage"),
    [
        pytest.param(_native('Generic { store: "S3",', 429), True, id="429-on-an-opened-connection"),
        pytest.param(_flattened("429 Too Many Requests", "TooManyRequests"), True, id="429-on-a-fresh-connection"),
        pytest.param(OSError(f"{_KEY}AWS Error UNKNOWN (HTTP status 429) during HeadObject operation: No response body."), True, id="429-to-pyarrow"),
        pytest.param(_flattened("400 Bad Request", "RequestTimeout"), True, id="a-request-timeout-on-a-fresh-connection"),
        pytest.param(_native('PermissionDenied { path: "root/__manifest/_versions/1.manifest",', 403), False, id="403-on-an-opened-connection"),
        pytest.param(_flattened("403 Forbidden", "AccessDenied"), False, id="403-on-a-fresh-connection"),
        pytest.param(OSError(f"{_KEY}AWS Error ACCESS_DENIED during HeadObject operation: No response body."), False, id="403-to-pyarrow"),
    ],
)
def test_a_4xx_is_an_outage_only_where_the_store_asks_to_be_asked_again(failure: Exception, outage: bool) -> None:
    """A 429 is the store's rate limit, and S3's 400 `RequestTimeout` a request it gave up receiving. A 403 is a refused or
    expired credential, which a retry meets again."""
    assert reads_as_store_outage(failure) is outage


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(EndpointConnectionError(endpoint_url="http://store:9000"), id="no-connection"),
        pytest.param(ReadTimeoutError(endpoint_url="http://store:9000"), id="no-answer-within-the-bound"),
        pytest.param(ConnectionClosedError(endpoint_url="http://store:9000"), id="connection-dropped"),
        pytest.param(answered(500, "InternalError"), id="500"),
        pytest.param(answered(429, "TooManyRequests"), id="429"),
        pytest.param(answered(400, "RequestTimeout"), id="a-request-the-store-gave-up-receiving"),
    ],
)
def test_a_store_the_s3_client_reports_as_not_answering_reads_as_an_outage(failure: Exception) -> None:
    assert reads_as_store_outage(failure)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(answered(403, "AccessDenied"), id="403"),
        pytest.param(answered(501, "NotImplemented"), id="a-capability-the-store-lacks"),
        pytest.param(_flattened("501 Not Implemented", "NotImplemented"), id="a-capability-the-store-lacks-on-a-fresh-connection"),
        pytest.param(_native('Generic { store: "S3",', 501), id="a-capability-the-store-lacks-on-an-opened-connection"),
        pytest.param(
            OSError(f"{_KEY}AWS Error UNKNOWN (HTTP status 501) during HeadObject operation: No response body."), id="a-capability-the-store-lacks-to-pyarrow"
        ),
        pytest.param(ParamValidationError(report="Bucket is required"), id="a-request-never-sent"),
    ],
)
def test_an_answer_a_retry_meets_again_is_no_outage(failure: Exception) -> None:
    assert not reads_as_store_outage(failure)
