"""A warehouse's encryption at rest reaches a client that writes to the object store itself, through its storage options.

The Rust object store ignores an option it does not know, so a misspelled one would write plaintext without an error
(names: `lance_docs/lance/guide/object_store.md`).
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.store_session import IssuedSession, WebIdentity


def _opts(*, server_side_encryption: str, sse_kms_key_id: str | None = None) -> StorageOptions:
    return lance_storage_options(
        "http://s3:9000",
        S3KeyPair(access_key_id="key", secret_access_key=SecretStr("secret")),
        "us-east-1",
        server_side_encryption=server_side_encryption,
        sse_kms_key_id=sse_kms_key_id,
    )


def test_a_kms_key_without_a_kms_algorithm_is_refused() -> None:
    """A store accepts the pair and ignores the key id, so an operator would believe their own key was in use."""
    with pytest.raises(ValueError, match="aws:kms"):
        _opts(server_side_encryption="AES256", sse_kms_key_id="arn:aws:kms:eu-north-1:1:key/abc")


def test_an_unknown_algorithm_is_refused() -> None:
    with pytest.raises(ValueError, match="AES256"):
        _opts(server_side_encryption="AES-256")


def _identity() -> WebIdentity:
    return WebIdentity(token_file=Path("projected-token"), endpoint="http://s3:9000", region="eu-north-1", role_arn="arn:aws:iam::0:role/r")


def _issued(*_a: object, **_kw: object) -> IssuedSession:
    return IssuedSession(
        key_pair=S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK"), session_token=SecretStr("ST")), expiration=datetime(2030, 1, 1, tzinfo=UTC)
    )


def test_the_vended_credential_carries_it_to_a_direct_writer() -> None:
    """The client writes to the object store without the catalog, so it learns of the encryption from these options alone."""
    from catalog.core.vending import EncryptionAtRest, WebIdentityVendor

    vendor = WebIdentityVendor(
        identity=_identity(),
        exchange=_issued,
        encryption=EncryptionAtRest(algorithm="aws:kms", kms_key_id="arn:aws:kms:eu-north-1:1:key/abc", bucket_key_enabled=True),
    )
    vended = vendor.vend(table_location="s3://bucket/ns/t.lance", tier="write", session_name="writer")
    assert vended is not None, "the vendor vended nothing at all"
    options = vended.as_storage_options()
    assert options.options.get("aws_server_side_encryption") == "aws:kms", (
        "the vended credential does not tell the writer to encrypt — the catalog is out of the path, so nothing else can"
    )
    assert options.options.get("aws_sse_kms_key_id") == "arn:aws:kms:eu-north-1:1:key/abc"
    assert options.options.get("aws_sse_bucket_key_enabled") == "true"
