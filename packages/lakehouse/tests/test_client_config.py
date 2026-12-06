"""S3 client construction: retry config (PS-01), per-client region, the credential it signs with, the endpoint env chain."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from lakehouse.storage import client as client_module
from lakehouse.storage.credential import S3KeyPair


def test_s3_client_retries_transient_errors_to_the_configured_attempts(monkeypatch):
    """Behavioural pin for PS-01: the retry policy must actually fire, not merely sit in Config.

    The textual pin above cannot catch the wrongPrescription PS-01 warned about — an
    unregister that PASSES the handler (or its `retry-config-s3` unique_id) really does
    strip botocore's retry handler, silently disabling the adaptive retries the Config
    block asks for. So this observes the behaviour: a transient 500 is retried to the
    configured 4 total attempts; a stripped handler drops that to 1 and fails here.
    """
    import pytest
    from botocore.awsrequest import AWSResponse
    from botocore.compat import HTTPHeaders
    from botocore.exceptions import ClientError

    from lakehouse.storage.client import s3_client

    # Retry backoff sleeps between attempts (botocore.endpoint); the delay is not under test.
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

    # Short-circuits the wire: botocore takes a non-None before-send response as THE
    # http response, so the retry loop runs for real with no network.
    client.meta.events.register("before-send.s3.HeadBucket", respond_500)
    with pytest.raises(ClientError):
        client.head_bucket(Bucket="smoke")

    assert attempts == 4  # 1 + the 3 retries Config(retries={"max_attempts": 3}) configures


def test_s3_client_region_overrides_the_env_for_this_client_only(monkeypatch):
    """A per-store region must reach the client, or every backend is pinned to `AWS_REGION`.

    The callers holding a region of their own (`lakehouse.storage.conditional_records`, whose
    `storage_options` carry one per warehouse) had no way to pass it through this seam, which is
    exactly what kept them on a hand-rolled `boto3.client`. Omitted still resolves from the env.
    """
    from lakehouse.storage.client import s3_client

    monkeypatch.setenv("AWS_REGION", "us-east-1")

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
    """A shared config file whose settings would move the region's endpoint (measured on botocore 1.43.58: with the
    file read, the AWS client addresses ``s3-fips.dualstack.us-east-1.amazonaws.com``)."""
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
    """Every boto3 client the lakehouse builds signs with the key pair it was handed and reads neither a profile nor a
    shared file the environment names, and one handed no pair is refused: botocore's default chain would sign with
    whatever it finds, which in a pod is a credential nobody scoped ([[XC-219]]). A shared credentials file can name only
    a pair, which the handed one beats, so no case reads one."""
    from botocore.awsrequest import AWSResponse
    from botocore.compat import HTTPHeaders

    from lakehouse.storage.errors import MissingStoreCredentialError
    from lakehouse.storage.options import StorageOptions, object_client

    for name in [name for name in os.environ if name.startswith(("AWS_", "BOTO_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    # The session is built once per process: a fresh one here reads this environment, so the case proves the pin.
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
    [pytest.param("http://rask", "http://rask", id="set"), pytest.param("", None, id="empty-is-unset")],
)
def test_configured_endpoint_reads_its_one_name_and_takes_empty_as_unset(monkeypatch: pytest.MonkeyPatch, value: str, expected: str | None) -> None:
    from lakehouse.storage.client import configured_endpoint

    monkeypatch.setenv("RASK_S3_ENDPOINT_URL", value)

    assert configured_endpoint() == expected


def test_a_store_client_is_built_from_a_key_pair_holding_both_halves_and_from_nothing_else() -> None:
    """The seam's own refusals: a credential of another shape, and a pair naming no key id while it carries a token,
    which botocore would otherwise complete from its default chain."""
    from lakehouse.storage.client import s3_client
    from lakehouse.storage.errors import MissingStoreCredentialError

    with pytest.raises(TypeError, match="S3KeyPair"):
        s3_client("http://store.invalid:9000", key_pair=cast("S3KeyPair", ("AKIA", "secret")))
    lone_token = S3KeyPair(access_key_id="", secret_access_key=SecretStr("secret"), session_token=SecretStr("token"))
    with pytest.raises(MissingStoreCredentialError, match="access_key_id"):
        s3_client("http://store.invalid:9000", key_pair=lone_token)
