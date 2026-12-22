"""A catalog that vends store sessions on a moto server that enforces IAM, and a key the store refuses.

A stock client in these tests brings the refused key, so what it reads or writes was signed with what the catalog vended.
It must bring one, because moto lets an unsigned request through.
"""

from pathlib import Path
from typing import Any, Final

import pytest
from pydantic import BaseModel


REGION: Final = "us-east-1"


class VendingStore(BaseModel):
    """The estate's bucket, the role the catalog assumes to reach it, and the token it exchanges for that role."""

    url: str
    bucket: str
    role_arn: str
    token_file: str


def vending_store(two_stores: Any, tmp_path: Path) -> VendingStore:  # noqa: ANN401 — conftest.TwoStores
    """The estate's bucket of `two_stores`, with the catalog's token written under `tmp_path`."""
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    return VendingStore(url=two_stores.url, bucket=two_stores.estate_bucket, role_arn=two_stores.role_on(two_stores.estate_bucket), token_file=str(token))


def vending_catalog_env(store: VendingStore, monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    """Set the environment for a catalog app built after this, on `store`'s bucket and with no store key anywhere.

    Announcing, authentication and authorization are off. `extra` sets or replaces any variable.
    """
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
    """A key `store` refuses, so a client holding it reads and writes only with what the catalog vends."""
    return {"aws_endpoint": store.url, "aws_region": REGION, "allow_http": "true", "aws_access_key_id": "AKIAUNKNOWN", "aws_secret_access_key": "unknown"}
