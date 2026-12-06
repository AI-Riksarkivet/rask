"""A conditional create of a record the store already holds is refused as a lost race, and the record there stays.

Every record the control root mints (a commit record, a table's commit turn, a history fence, a file identity) is
written once through ``conditional_records.create_json``, and the store arbitrates the race with ``If-None-Match: *``.
The loser's refusal is its own class, never an ``OSError``: a caller answering an ``except OSError`` as an outage
would turn a lost race into a 503. Driven on a moto server, which honours the condition as S3 does; the store's other
answers and their classes are ``test_errors.py``'s.
"""

import json
import uuid

import boto3
import pytest

from lakehouse.storage import conditional_records
from lakehouse.storage.errors import PreconditionFailedError
from lakehouse.storage.options import StorageOptions


def test_a_second_create_of_a_record_is_refused_and_leaves_the_first(moto_url: str) -> None:
    bucket = f"ctrl-{uuid.uuid4().hex[:12]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="ak", aws_secret_access_key="sk")
    s3.create_bucket(Bucket=bucket)
    options = StorageOptions.from_flat({"endpoint": moto_url, "access_key_id": "ak", "secret_access_key": "sk", "region": "us-east-1"})
    conditional_records.create_json(f"s3://{bucket}", options, "_records/r.json", record={"writer": "first"})

    with pytest.raises(conditional_records.RecordExistsError) as caught:
        conditional_records.create_json(f"s3://{bucket}", options, "_records/r.json", record={"writer": "second"})

    held = json.loads(s3.get_object(Bucket=bucket, Key="_records/r.json")["Body"].read())
    assert (isinstance(caught.value, OSError), type(caught.value.__cause__), held) == (False, PreconditionFailedError, {"writer": "first"})
