"""A registry record is signed with its storage options' own region and session token, through the storage seam.

`lakehouse.storage` is the estate's canonical S3 seam: path-style addressing, s3v4 signing, adaptive retries, connect/read
timeouts and the endpoint/CA/insecure env resolution live there once, and a raw `boto3.client("s3", ...)` inherits
botocore's defaults instead, which include no timeouts.

The registry's own `storage_options` carry a per-warehouse `region` and, when the caller was handed vended credentials, a
`session_token`. Both must reach the signed request: a dropped region silently pins the warehouse to `AWS_REGION`, and a
dropped token makes a scoped credential sign as an unknown identity. Read here off the request a moto server is sent,
through the event hook of the one boto3 session every client of the seam is built from.
"""

import json
import uuid
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.awsrequest import AWSPreparedRequest

from lakehouse.storage import conditional_records
from lakehouse.storage.client import aws_session
from lakehouse.storage.options import StorageOptions


@pytest.fixture
def sent() -> Iterator[list[AWSPreparedRequest]]:
    """Each PutObject request a client of the seam sends, as signed."""
    requests: list[AWSPreparedRequest] = []

    def keep(request: AWSPreparedRequest, **_kwargs: Any) -> None:
        requests.append(request)

    events = aws_session()._session.get_component("event_emitter")
    events.register("before-send.s3.PutObject", keep, unique_id="test-records-sent")
    yield requests
    events.unregister("before-send.s3.PutObject", unique_id="test-records-sent")


def _header(request: AWSPreparedRequest, name: str) -> str | None:
    """A header of the signed request as text: botocore holds each value as ``str`` or ``bytes``."""
    value = request.headers.get(name)
    return value.decode() if isinstance(value, bytes) else value


@pytest.fixture
def bucket(moto_url: str) -> str:
    name = f"ctrl-{uuid.uuid4().hex[:12]}"
    boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="ak", aws_secret_access_key="sk").create_bucket(Bucket=name)
    return name


@pytest.mark.parametrize(
    ("options", "scope", "token"),
    [
        pytest.param({"region": "eu-north-1", "session_token": "tok"}, "/eu-north-1/s3/aws4_request", "tok", id="a-vended-credential-in-its-region"),
        pytest.param({}, "/us-east-1/s3/aws4_request", None, id="no-region-signs-for-the-default-not-the-environment"),
    ],
)
def test_a_record_is_signed_with_its_options_region_and_token(
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    bucket: str,
    sent: list[AWSPreparedRequest],
    options: dict[str, str],
    scope: str,
    token: str | None,
) -> None:
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    so = StorageOptions.from_flat({"endpoint": moto_url, "access_key_id": "ak", "secret_access_key": "sk", **options})

    conditional_records.create_json(f"s3://{bucket}/prefix", so, "_locations/abc.json", record={"holder": "wh-a$db$t"})

    [request] = sent
    authorization = _header(request, "Authorization") or ""
    assert authorization.startswith(f"AWS4-HMAC-SHA256 Credential=ak/{authorization.split('/')[1]}{scope}")
    assert (_header(request, "X-Amz-Security-Token"), _header(request, "If-None-Match")) == (token, "*")
    stored = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="ak", aws_secret_access_key="sk").get_object(
        Bucket=bucket, Key="prefix/_locations/abc.json"
    )
    assert json.loads(stored["Body"].read()) == {"holder": "wh-a$db$t"}
