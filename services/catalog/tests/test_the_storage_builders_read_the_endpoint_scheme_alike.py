"""Lance and pyarrow must reach the same store for one configured endpoint, however its scheme is written.

Lance reads the scheme in any case, and builds no client for a plaintext endpoint when `allow_http` is false. pyarrow
accepts only a lowercase scheme. The endpoint's path is part of the address for both. An empty endpoint is AWS, over TLS.
"""

import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import lance
import pyarrow.fs as pafs
import pytest
from pydantic import SecretStr

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import s3_filesystem
from tests.catalog_settings import catalog_settings


def _lance(endpoint: str) -> str:
    return lance_storage_options(endpoint, S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK")), "us-east-1").options["allow_http"]


def _catalog(endpoint: str) -> str:
    return catalog_settings(LANCE_S3_ENDPOINT=endpoint).namespace_properties()["storage.allow_http"]


_BUILDERS: dict[str, Callable[[str], str]] = {
    "lance_storage_options": _lance,
    "namespace_properties": _catalog,
}


@pytest.mark.parametrize("builder", _BUILDERS)
@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("HTTP://rustfs:9000", "true"),
        ("HTTPS://s3.example.com", "false"),
    ],
)
def test_allow_http_follows_the_scheme_in_any_case(builder: str, endpoint: str, expected: str) -> None:
    assert _BUILDERS[builder](endpoint) == expected


_PYARROW_CASES = [
    ("http://rustfs:9000/", "http", "rustfs:9000"),
    ("http://rustfs:9000/tenant/", "http", "rustfs:9000/tenant"),
    ("HTTP://rustfs:9000", "http", "rustfs:9000"),
    ("HTTPS://s3.example.com", "https", "s3.example.com"),
    ("", "https", ""),
]


@pytest.mark.parametrize(("endpoint", "scheme", "host"), _PYARROW_CASES)
def test_the_pyarrow_filesystem_reads_the_scheme_by_the_same_rule(endpoint: str, scheme: str, host: str) -> None:
    built = s3_filesystem(lance_storage_options(endpoint, S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK")), "us-east-1"))

    assert built == pafs.S3FileSystem(access_key="AK", secret_key="SK", endpoint_override=host, scheme=scheme, region="us-east-1")
    assert (scheme == "http") == (_lance(endpoint) == "true"), "pyarrow and Lance disagree on whether this endpoint is plaintext"


_EMPTY_LISTING = (
    b'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"<Name>bucket</Name><KeyCount>0</KeyCount><IsTruncated>false</IsTruncated></ListBucketResult>"
)
_UPLOAD_STARTED = (
    b'<?xml version="1.0" encoding="UTF-8"?><InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"<Bucket>bucket</Bucket><Key>key</Key><UploadId>upload</UploadId></InitiateMultipartUploadResult>"
)
_UPLOAD_COMPLETED = (
    b'<?xml version="1.0" encoding="UTF-8"?><CompleteMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b'<Bucket>bucket</Bucket><Key>key</Key><ETag>"etag"</ETag></CompleteMultipartUploadResult>'
)


@pytest.fixture
def s3_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[str]]]:
    """A plaintext S3 stand-in on a free port. Yields its base URL and the request lines it received.

    It answers just enough for both clients to show which path they address without retrying.
    """
    monkeypatch.delenv("AWS_ALLOW_HTTP", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # answers the SDK's `Expect: 100-continue`, which otherwise waits 1 s

        def _answer(self) -> None:
            received.append(f"{self.command} {self.path}")
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            query = urlsplit(self.path).query
            status, body = 404, b""
            if self.command == "GET" and "list-type=2" in query:
                status, body = 200, _EMPTY_LISTING
            elif self.command == "POST":
                status, body = 200, _UPLOAD_COMPLETED if "uploadId=" in query else _UPLOAD_STARTED
            elif self.command == "PUT":
                status = 200
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"etag"')
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_HEAD = do_PUT = do_POST = do_DELETE = _answer

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib's own parameter name
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", received
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("path", ["", "/tenant/"])
def test_pyarrow_addresses_the_root_lance_addresses(s3_stub: tuple[str, list[str]], path: str) -> None:
    url, received = s3_stub
    options = lance_storage_options(f"{url}{path}", S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK")), "us-east-1")
    root = path.rstrip("/")

    with pytest.raises(ValueError, match="not found"):
        lance.dataset("s3://bucket/key", storage_options=options.in_clear())
    assert received[0].startswith(f"GET {root}/bucket?"), received

    received.clear()
    s3_filesystem(options).get_file_info("bucket/key")
    assert received[0] == f"HEAD {root}/bucket/key", received
