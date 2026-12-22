"""A store named without an endpoint is AWS itself, and it is read with the key pair the options name.

Otherwise an object would be written under one identity and read under whichever role the pod holds. The environment here
names another key pair and points `AWS_ENDPOINT_URL` at the store, so a read that used it would be seen.
"""

from collections.abc import Iterator
from typing import Any

import boto3
import pyarrow.fs as pafs
import pytest
from pydantic import SecretStr

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import is_lance_dataset_root
from lakehouse.storage.options import REGION, StorageOptions
from tests.integration import store_requests


_BUCKET = "tables-at-aws"


@pytest.fixture
def store(moto_url: str) -> Iterator[store_requests.CountedStore]:
    """The moto server behind a counting proxy, holding one version of a table under `t/`."""
    seed = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="seed", aws_secret_access_key="seed", region_name="us-east-1")
    seed.create_bucket(Bucket=_BUCKET)
    seed.put_object(Bucket=_BUCKET, Key="t/_versions/1.manifest", Body=b"manifest")
    with store_requests.counted(moto_url) as counted:
        yield counted


def test_a_read_on_a_root_naming_no_endpoint_signs_with_the_options_key_pair(store: store_requests.CountedStore, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "AMBIENT",
        "AWS_SECRET_ACCESS_KEY": "ambient-secret",
        "AWS_ENDPOINT_URL": store.url,
        "AWS_ENDPOINT_URL_S3": store.url,
        "AWS_EC2_METADATA_DISABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)
    options = StorageOptions(key_pair=S3KeyPair(access_key_id="PAIR", secret_access_key=SecretStr("pair-secret")), options={REGION: "us-east-1"})
    filesystem = pafs.S3FileSystem

    with store_requests.at_aws_proper(store) as aws:

        def routed(*args: Any, **kwargs: Any) -> pafs.S3FileSystem:  # noqa: ANN401 — pyarrow's own arguments, every one passed on
            return filesystem(*args, **kwargs, proxy_options=aws.proxy, tls_ca_file_path=aws.ca_file)

        monkeypatch.setattr(pafs, "S3FileSystem", routed)
        found = is_lance_dataset_root(f"s3://{_BUCKET}/t", options)

    assert found
    assert {request.access_key for request in store.taken()} == {"PAIR"}


def test_a_record_write_on_a_root_naming_no_endpoint_addresses_aws_and_no_endpoint_the_environment_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store the pod's environment names would otherwise receive the record and a request signed with the key pair."""
    from lakehouse.storage.options import object_client

    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "RASK_S3_ENDPOINT_URL"):
        monkeypatch.setenv(name, "http://ambient.example:9000")
    options = StorageOptions(key_pair=S3KeyPair(access_key_id="PAIR", secret_access_key=SecretStr("pair-secret")), options={REGION: "eu-north-1"})

    client = object_client(options)

    assert client.meta.endpoint_url == "https://s3.eu-north-1.amazonaws.com"
