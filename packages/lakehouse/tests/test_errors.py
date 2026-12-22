"""Each failure of the object store becomes one of the library's own errors, and any other exception passes unchanged.

moto raises the botocore errors it can; a server error or a 501 is a `ClientError` built in the shape botocore gives it.
"""

from collections.abc import Callable
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ParamValidationError
from moto import mock_aws

from lakehouse.storage.errors import (
    BucketExistsError,
    BucketNotFoundError,
    ObjectNotFoundError,
    PreconditionFailedError,
    StorageError,
    StoreRefusedError,
    StoreUnansweredError,
    WriteConflictError,
    store_call,
)
from tests.store_answers import answered


def _get_from_a_missing_bucket(client: Any) -> None:
    client.get_object(Bucket="ghost", Key="k")


def _get_a_missing_key(client: Any) -> None:
    client.create_bucket(Bucket="bkt")
    client.get_object(Bucket="bkt", Key="k")


def _put_over_a_moved_record(client: Any) -> None:
    client.create_bucket(Bucket="bkt")
    client.put_object(Bucket="bkt", Key="k", Body=b"{}")
    client.put_object(Bucket="bkt", Key="k", Body=b"{}", IfMatch='"not-its-etag"')


def _create_a_bucket_it_owns(_client: Any) -> None:
    # Outside us-east-1, where S3 answers a second create of one's own bucket 200.
    west = boto3.client("s3", region_name="eu-west-1")
    for _ in range(2):
        west.create_bucket(Bucket="bkt", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})


def _delete_a_bucket_holding_an_object(client: Any) -> None:
    client.create_bucket(Bucket="bkt")
    client.put_object(Bucket="bkt", Key="k", Body=b"{}")
    client.delete_bucket(Bucket="bkt")


@pytest.mark.parametrize(
    ("call", "raised"),
    [
        pytest.param(_get_from_a_missing_bucket, BucketNotFoundError, id="no-such-bucket"),
        pytest.param(_get_a_missing_key, ObjectNotFoundError, id="no-such-key"),
        pytest.param(_put_over_a_moved_record, PreconditionFailedError, id="precondition-failed"),
        pytest.param(_create_a_bucket_it_owns, BucketExistsError, id="bucket-already-there"),
        pytest.param(_delete_a_bucket_holding_an_object, StoreRefusedError, id="bucket-not-empty"),
    ],
)
@mock_aws
def test_each_answer_the_store_gives_is_its_own_class_chained_to_the_clients(call: Callable[[Any], None], raised: type[StorageError]) -> None:
    with pytest.raises(StorageError) as caught, store_call("doing it"):
        call(boto3.client("s3", region_name="us-east-1"))

    assert type(caught.value) is raised
    assert isinstance(caught.value.__cause__, ClientError)


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        pytest.param(answered(503, "SlowDown"), StoreUnansweredError, id="a-server-error"),
        pytest.param(answered(501, "NotImplemented"), StoreRefusedError, id="a-capability-the-store-lacks"),
        pytest.param(answered(400, "RequestTimeout"), StoreUnansweredError, id="a-request-the-store-gave-up-receiving"),
    ],
)
def test_what_the_store_did_not_get_to_is_no_answer_and_a_501_is_a_refusal(failure: ClientError, raised: type[StorageError]) -> None:
    """The status alone misleads twice: a 501 says the store lacks what was asked, and a 400 `RequestTimeout` that it gave up
    on a request it had not finished receiving."""
    with pytest.raises(StorageError) as caught, store_call("writing b/k"):
        raise failure

    assert type(caught.value) is raised
    assert caught.value.__cause__ is failure


def test_a_409_is_a_write_that_met_another_in_flight_whatever_code_names_it() -> None:
    """The write it met may still fail, so a 409 does not say, as a 412 does, that the condition was false."""
    failure = answered(409, "OperationAborted")
    with pytest.raises(StorageError) as caught, store_call("replacing b/k"):
        raise failure

    assert type(caught.value) is WriteConflictError
    assert caught.value.__cause__ is failure


def test_no_connection_is_no_answer() -> None:
    failure = EndpointConnectionError(endpoint_url="http://store:9000")
    with pytest.raises(StoreUnansweredError) as caught, store_call("reading b/k"):
        raise failure

    assert caught.value.__cause__ is failure


def test_a_missing_object_is_caught_as_a_file_not_found() -> None:
    with pytest.raises(FileNotFoundError) as caught, store_call("reading b/k"):
        raise answered(404, "NoSuchKey")

    assert type(caught.value) is ObjectNotFoundError


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(KeyError("ETag"), id="not-the-clients"),
        pytest.param(ParamValidationError(report="Missing required parameter in input: Bucket"), id="a-call-the-client-refuses-to-make"),
    ],
)
def test_a_failure_that_is_no_answer_of_the_stores_passes_through_as_itself(failure: Exception) -> None:
    """Mapped to a storage error, a defect in our own call would be retried or answered as an outage."""
    with pytest.raises(type(failure)) as caught, store_call("reading b/k"):
        raise failure

    assert caught.value is failure
