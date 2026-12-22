"""What an S3 client is built with: its retries, its region, the credential it signs with and the endpoint it calls."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from lakehouse.storage import client as client_module
from lakehouse.storage.credential import S3KeyPair


def test_s3_client_retries_transient_errors_to_the_configured_attempts(monkeypatch):
    """A client whose botocore retry handler was unregistered keeps the retry config and asks once, so attempts are counted."""
    import pytest
    from botocore.awsrequest import AWSResponse
    from botocore.compat import HTTPHeaders
    from botocore.exceptions import ClientError

    from lakehouse.storage.client import s3_client

    # botocore sleeps between attempts.
    monkeypatch.setattr("time.sleep", lambda _s: None)

    client = s3_client("http://s3.invalid", key_pair=_PASSED)
    attempts = 0

    class _EmptyBody:
        def stream(self):
            yield b""

    def respond_500(request, **_kwargs):
        nonlocal attempts
        attempts += 1
        return AWSResponse(request.url, 500, HTTPHeaders(), _EmptyBody())

    # botocore takes a before-send handler's return value as the HTTP response, so the retry loop runs with no network.
    client.meta.events.register("before-send.s3.HeadBucket", respond_500)
    with pytest.raises(ClientError):
        client.head_bucket(Bucket="smoke")

    assert attempts == 4  # 1 + the 3 retries Config(retries={"max_attempts": 3}) configures


def test_s3_client_signs_for_the_region_its_caller_names_and_never_the_environments(monkeypatch):
    """Each warehouse's store may be in a region of its own; a caller that names none gets the default region."""
    from lakehouse.storage.client import s3_client

    monkeypatch.setenv("AWS_REGION", "eu-west-1")

    assert s3_client(key_pair=_PASSED, region="eu-north-1").meta.region_name == "eu-north-1"
    assert s3_client(key_pair=_PASSED).meta.region_name == "us-east-1"


#: A pair the environment names, so a request signed with it is told apart from the one the caller passed.
_AMBIENT = "AKIDAMBIENT"
_PASSED = S3KeyPair(access_key_id="AKIDPASSED", secret_access_key=SecretStr("passed-secret"), session_token=SecretStr("passed-token"))
_KEYS = f"aws_access_key_id = {_AMBIENT}\naws_secret_access_key = ambient-secret\n"


def _an_ambient_pair(_tmp: Path) -> dict[str, str]:
    return {"AWS_ACCESS_KEY_ID": _AMBIENT, "AWS_SECRET_ACCESS_KEY": "ambient-secret", "AWS_SESSION_TOKEN": "ambient-token"}


def _a_profile_nobody_wrote(_tmp: Path) -> dict[str, str]:
    return {"AWS_PROFILE": "absent"}


def _a_config_file(tmp: Path) -> dict[str, str]:
    """A shared config file which, if read, sends the client to `s3-fips.dualstack.us-east-1.amazonaws.com`."""
    (tmp / "config").write_text(f"[default]\n{_KEYS}use_dualstack_endpoint = true\nuse_fips_endpoint = true\n")
    return {"AWS_CONFIG_FILE": str(tmp / "config")}


@pytest.mark.parametrize(
    ("environment", "endpoint", "addressed"),
    [
        pytest.param(_an_ambient_pair, "http://store.invalid:9000", "http://store.invalid:9000/bucket", id="an-ambient-pair"),
        pytest.param(_a_profile_nobody_wrote, "http://store.invalid:9000", "http://store.invalid:9000/bucket", id="a-profile-nobody-wrote"),
        pytest.param(_a_config_file, "", "https://s3.amazonaws.com/bucket", id="a-config-file-on-aws-proper"),
    ],
)
def test_a_store_client_signs_with_the_pair_it_is_given_and_no_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environment: Callable[[Path], dict[str, str]], endpoint: str, addressed: str
) -> None:
    """botocore's default chain signs with whatever the environment holds, which in a pod is a credential nobody scoped."""
    from botocore.awsrequest import AWSResponse
    from botocore.compat import HTTPHeaders

    from lakehouse.storage.errors import MissingStoreCredentialError
    from lakehouse.storage.options import StorageOptions, object_client

    for name in [name for name in os.environ if name.startswith(("AWS_", "BOTO_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    # The boto3 session is built once per process, so a fresh one is needed to read this environment.
    client_module.aws_session.cache_clear()
    options = {"aws_endpoint": endpoint} if endpoint else {}
    signed: list[tuple[str, dict[str, str]]] = []

    class _EmptyBody:
        def stream(self, **_kwargs: object) -> Iterator[bytes]:
            yield b""

    # No return annotation: botocore-stubs types every event handler `-> None`, and a before-send one returns the response.
    def answer(request: Any, **_kwargs: object):
        signed.append((request.url, {name: value.decode() if isinstance(value, bytes) else value for name, value in request.headers.items()}))
        return AWSResponse(request.url, 200, HTTPHeaders(), _EmptyBody())

    client = object_client(StorageOptions(key_pair=_PASSED, options=options))
    client.meta.events.register("before-send.s3.HeadBucket", answer)
    client.head_bucket(Bucket="bucket")

    ((url, headers),) = signed
    assert url == addressed
    assert f"Credential={_PASSED.access_key_id}/" in headers["Authorization"]
    assert headers["X-Amz-Security-Token"] == "passed-token"
    with pytest.raises(MissingStoreCredentialError, match="key pair"):
        object_client(StorageOptions(options=options))


@pytest.mark.parametrize(
    ("value", "expected"),
    [pytest.param("http://rask", "http://rask", id="set"), pytest.param("", "https://s3.eu-north-1.amazonaws.com", id="empty-is-unset")],
)
def test_a_client_given_no_endpoint_reads_the_deployments_one_name_and_takes_empty_as_unset(monkeypatch: pytest.MonkeyPatch, value: str, expected: str) -> None:
    from lakehouse.storage.client import s3_client

    monkeypatch.setenv("RASK_S3_ENDPOINT_URL", value)

    assert s3_client(key_pair=_PASSED, region="eu-north-1").meta.endpoint_url == expected


def test_a_store_client_is_built_from_a_key_pair_holding_both_halves_and_from_nothing_else() -> None:
    """botocore would complete a pair that names no key id from its default chain."""
    from lakehouse.storage.client import s3_client
    from lakehouse.storage.errors import MissingStoreCredentialError

    with pytest.raises(TypeError, match="S3KeyPair"):
        s3_client("http://store.invalid:9000", key_pair=cast("S3KeyPair", ("AKIA", "secret")))
    lone_token = S3KeyPair(access_key_id="", secret_access_key=SecretStr("secret"), session_token=SecretStr("token"))
    with pytest.raises(MissingStoreCredentialError, match="access_key_id"):
        s3_client("http://store.invalid:9000", key_pair=lone_token)
