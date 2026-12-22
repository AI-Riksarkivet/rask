"""A credential vended for AWS proper names no endpoint and permits no plaintext."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from catalog.core.vending import WebIdentityVendor
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.store_session import IssuedSession, WebIdentity


def _fake_exchange(*_: Any, **__: Any) -> IssuedSession:
    return IssuedSession(
        key_pair=S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK"), session_token=SecretStr("TOK")), expiration=datetime(2030, 1, 1, tzinfo=UTC)
    )


def test_a_vend_against_aws_proper_permits_no_plaintext() -> None:
    """`allow_http` follows the endpoint's scheme. With no endpoint configured the store is AWS's own, which is `https://`."""
    identity = WebIdentity(token_file=Path("projected-token"), endpoint=None, region="us-east-1", role_arn="arn:aws:iam::000000000000:role/vend")
    vended = WebIdentityVendor(identity=identity, exchange=_fake_exchange).vend(table_location="s3://bucket/tbl", tier="read", session_name="reader")
    assert vended is not None
    opts = vended.as_storage_options().in_clear()
    assert "aws_endpoint" not in opts
    assert opts["allow_http"] == "false", "a credential for AWS proper permits plaintext"
