"""A table-scoped credential signs requests with its session token, which is the part that limits it to the table.

The Rust object store ignores an option it does not know, so a misspelled token key would be dropped without an error.
"""

import contextlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import boto3
import pytest
from pydantic import SecretStr

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import fs_and_base, lance_storage_options


def test_the_builder_emits_no_token_key_when_the_credential_is_static() -> None:
    """A blank environment variable yields `""`, which the object store would sign with as if it were a token."""
    built = lance_storage_options(
        "http://s3:9000", S3KeyPair(access_key_id="AKIA", secret_access_key=SecretStr("secret"), session_token=SecretStr("")), "us-east-1"
    ).in_clear()
    assert "aws_session_token" not in built
    assert "session_token" not in built


def test_a_built_option_set_actually_signs_with_the_token() -> None:
    """pylance opens a table at a listener that keeps the request's headers."""
    import lance

    captured: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — stdlib's own parameter name
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        options = lance_storage_options(
            f"http://127.0.0.1:{server.server_address[1]}",
            S3KeyPair(access_key_id="AKIA", secret_access_key=SecretStr("secret"), session_token=SecretStr("TOKEN-ABC")),
            "us-east-1",
        )
        # The listener answers 404, so the open always fails.
        with contextlib.suppress(OSError, ValueError):
            lance.dataset("s3://bucket/t", storage_options=options.in_clear())
    finally:
        server.shutdown()

    assert captured, "Lance never reached the endpoint, so nothing was signed"
    assert captured[0].get("x-amz-security-token") == "TOKEN-ABC"


def test_a_filesystem_from_the_resolver_is_refused_a_bucket(moto_url: str) -> None:
    """Buckets are the platform's to make; a process writing to a missing one has been pointed at the wrong store."""
    options = lance_storage_options(moto_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    fs, base = fs_and_base("s3://unprovisioned/control", options)

    with pytest.raises(OSError, match="allow_bucket_creation"):
        fs.create_dir(base.split("/", 1)[0])

    store = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    assert "unprovisioned" not in {bucket["Name"] for bucket in store.list_buckets()["Buckets"]}
