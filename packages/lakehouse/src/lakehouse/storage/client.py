"""The boto3 S3 client for any S3-compatible store.

A client signs only with the key pair its caller passes. It never looks for a credential in its surroundings.
"""

import os
from functools import cache
from typing import TYPE_CHECKING, Any, Final

import boto3
import urllib3
from botocore.config import Config
from botocore.session import Session as BotocoreSession
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.errors import MissingStoreCredentialError


if TYPE_CHECKING:
    from boto3.session import Session
    from mypy_boto3_s3.client import S3Client as _BotoS3Client


#: The boto3 S3 client's type, named here because `mypy_boto3_s3` is installed for type checking only.
type S3Client = _BotoS3Client

#: The connections a client's pool keeps: as many as the widest fan-out that shares one client,
#: `lakehouse.storage.stored_objects.identities`. A smaller pool closes the others and opens them again.
MAX_POOL_CONNECTIONS: Final = 16

#: The region signed for when nobody names one; the ambient `AWS_REGION` is never used. It is the one RustFS serves.
DEFAULT_REGION: Final = "us-east-1"

_TRUE_FLAGS = ("1", "true", "yes")


class S3EnvSettings(BaseSettings):
    """The deployment's own S3 endpoint and TLS settings; an empty variable counts as unset."""

    model_config = SettingsConfigDict(case_sensitive=True, extra="ignore", env_ignore_empty=True)

    endpoint: str | None = Field(default=None, validation_alias="RASK_S3_ENDPOINT_URL")
    insecure: bool = Field(default=False, validation_alias="RASK_S3_INSECURE")
    ca_bundle: str | None = Field(default=None, validation_alias="RASK_S3_CA_BUNDLE")

    @field_validator("insecure", mode="before")
    @classmethod
    def _only_a_true_word_skips_verification(cls, value: object) -> object:
        """Turn verification off for `1`, `true` or `yes` in any case; any other word leaves it on."""
        return value.lower() in _TRUE_FLAGS if isinstance(value, str) else value


def configured_endpoint() -> str | None:
    """The deployment's own S3 endpoint, which `s3_client` uses when given none."""
    return S3EnvSettings().endpoint


def s3_client(endpoint: str | None = None, *, key_pair: S3KeyPair, region: str | None = None, insecure: bool | None = None) -> S3Client:
    """Build an S3 client signed by `key_pair`; whatever else is not passed comes from the environment.

    Pass the endpoint of a store that is not the deployment's own: the wrong store may answer an empty listing where an error
    is expected.

    Raises:
        TypeError: `key_pair` is not an `S3KeyPair`.
        MissingStoreCredentialError: `key_pair` has no key id or no secret.
    """
    env = S3EnvSettings()
    return _client(endpoint or env.endpoint, env, key_pair=key_pair, region=region, insecure=insecure)


def aws_s3_client(*, key_pair: S3KeyPair, region: str) -> S3Client:
    """Build an S3 client for AWS's own endpoint in `region`, signed by `key_pair`.

    It ignores every endpoint the environment names, which would otherwise be sent the signed requests and the bytes.

    Raises:
        TypeError: `key_pair` is not an `S3KeyPair`.
        MissingStoreCredentialError: `key_pair` has no key id or no secret.
    """
    return _client(None, S3EnvSettings(), key_pair=key_pair, region=region, insecure=None)


@cache
def aws_session() -> Session:
    """The process's one boto3 session, which reads no profile and no shared file.

    boto3's default session follows `AWS_PROFILE` and the files the environment names, so one variable could change every
    client, or stop them from being built. It is built once because a session is slow to build.
    """
    # Each entry is (config file key, environment variables, default, converter).
    unread = {
        "profile": (None, None, None, None),
        "config_file": (None, None, os.devnull, None),
        "credentials_file": (None, None, os.devnull, None),
    }
    return boto3.session.Session(botocore_session=BotocoreSession(session_vars=unread))


class _Signing(BaseModel):
    """The credential arguments a boto3 client is built with."""

    model_config = ConfigDict(frozen=True)

    aws_access_key_id: str
    aws_secret_access_key: str = Field(repr=False)
    aws_session_token: str | None = Field(default=None, repr=False)


def _signing(key_pair: S3KeyPair) -> _Signing:
    """The credential arguments for `key_pair`.

    A pair that lacks a half is refused, because botocore would sign with whatever its default chain finds.

    Raises:
        TypeError: `key_pair` is not an `S3KeyPair`.
        MissingStoreCredentialError: `key_pair` has no key id or no secret.
    """
    if not isinstance(key_pair, S3KeyPair):
        raise TypeError(f"a store client signs with an S3KeyPair, not {type(key_pair).__name__}")
    secret = key_pair.secret_access_key.get_secret_value()
    if missing := [name for name, value in (("access_key_id", key_pair.access_key_id), ("secret_access_key", secret)) if not value]:
        raise MissingStoreCredentialError(f"the key pair names no {' and no '.join(missing)}, so no store client is built")
    token = key_pair.session_token.get_secret_value() if key_pair.session_token is not None else None
    return _Signing(aws_access_key_id=key_pair.access_key_id, aws_secret_access_key=secret, aws_session_token=token or None)


def tls_verification(env: S3EnvSettings, *, insecure: bool | None = None) -> str | bool | None:
    """How a client of the store or its STS checks the certificate it meets: botocore's `verify`.

    The deployment's CA file wins. Without one, `insecure`, or the deployment's own flag where the caller names none, turns
    the check off. Otherwise the answer is `None`: botocore's default roots.
    """
    if env.ca_bundle:
        return env.ca_bundle
    if not (env.insecure if insecure is None else insecure):
        return None
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    return False


def _client(endpoint: str | None, env: S3EnvSettings, *, key_pair: S3KeyPair, region: str | None, insecure: bool | None) -> S3Client:
    """Build the client; an `endpoint` of `None` is AWS's own for the region."""
    signing = _signing(key_pair)
    cfg = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},  # RustFS refuses virtual-hosted signing
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        retries={"max_attempts": 3, "mode": "adaptive"},
        connect_timeout=10,
        read_timeout=60,
        max_pool_connections=MAX_POOL_CONNECTIONS,
    )
    if endpoint is None:
        # Ignore `AWS_ENDPOINT_URL` and its like. The option is missing from botocore's type stub, hence the map.
        unlisted: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
        cfg = cfg.merge(Config(**unlisted))
    return aws_session().client(
        "s3",
        endpoint_url=endpoint,
        region_name=region or DEFAULT_REGION,
        config=cfg,
        verify=tls_verification(env, insecure=insecure),
        aws_access_key_id=signing.aws_access_key_id,
        aws_secret_access_key=signing.aws_secret_access_key,
        aws_session_token=signing.aws_session_token,
    )


__all__ = [
    "DEFAULT_REGION",
    "MAX_POOL_CONNECTIONS",
    "S3Client",
    "S3EnvSettings",
    "aws_s3_client",
    "aws_session",
    "configured_endpoint",
    "s3_client",
    "tls_verification",
]
