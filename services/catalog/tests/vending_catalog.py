"""A catalog that vends its store's sessions, on a moto server that enforces IAM, and the key a stock client brings.

For the tests that drive a stock Lance client on what the catalog vends. The catalog holds no key: its projected token is
exchanged on moto's STS for sessions under a role that may read the bucket (ADR 0170), its own and each vend's. The
client brings its own key, one the store refuses, as an ambient key outside the governed estate is; the process
environment carries no ``AWS_*`` key and instance metadata is off. So a client that reads or writes did so signed with
what the catalog vended, over what it brought. moto lets an unsigned request through, so a client with no credential at
all would prove nothing.
"""

from pathlib import Path
from typing import Any, Final

import pytest
from pydantic import BaseModel


REGION: Final = "us-east-1"


class VendingStore(BaseModel):
    """The estate bucket, a role allowed it that the catalog's token is exchanged for, and the projected token."""

    url: str
    bucket: str
    role_arn: str
    token_file: str


def vending_store(two_stores: Any, tmp_path: Path) -> VendingStore:  # noqa: ANN401 — conftest.TwoStores
    """The estate bucket of ``two_stores`` as a vending catalog reaches it, its projected token written under ``tmp_path``."""
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    return VendingStore(url=two_stores.url, bucket=two_stores.estate_bucket, role_arn=two_stores.role_on(two_stores.estate_bucket), token_file=str(token))


def vending_catalog_env(store: VendingStore, monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    """Set the environment a catalog app built after this reads: its root and control root on ``store``'s bucket, its
    store session and every vend exchanged on moto's STS, no announcing, no authentication or authorization, no key of its
    own anywhere in the environment; ``extra`` sets or replaces any of it."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{store.bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{store.bucket}",
        "LANCE_S3_ENDPOINT": store.url,
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": store.token_file,
        "LANCE_S3_STS_ENDPOINT": store.url,
        "LANCE_S3_ASSUME_ROLE_ARN": store.role_arn,
        "LANCE_VENDING_MODE": "web_identity",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        "AWS_EC2_METADATA_DISABLED": "true",
        **extra,
    }.items():
        monkeypatch.setenv(key, value)
    for ambient in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "LANCE_S3_ACCESS_KEY_ID", "LANCE_S3_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(ambient, raising=False)
    from catalog.core.config import get_settings

    get_settings.cache_clear()


def refused_key(store: VendingStore) -> dict[str, str]:
    """A key ``store`` refuses, as an ambient key outside the governed estate is: a client holding it reads and writes only
    on what the catalog vends it."""
    return {"aws_endpoint": store.url, "aws_region": REGION, "allow_http": "true", "aws_access_key_id": "AKIAUNKNOWN", "aws_secret_access_key": "unknown"}
