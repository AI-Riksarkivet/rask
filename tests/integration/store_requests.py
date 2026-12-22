"""A proxy in front of an S3 store that keeps every request, and answers 503 to the ones a test names.

Lance's and pyarrow's native S3 clients offer no Python hook, so their requests are counted on the wire. The Host header
is forwarded as sent, or the store would refuse the SigV4 signature.
"""

import datetime
import http.client
import http.server
import re
import ssl
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import cast

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import BaseModel


#: The access key id in a SigV4 `Authorization` header.
_CREDENTIAL = re.compile(r"Credential=([^/]+)/")
#: Headers that describe one hop's connection, never forwarded across it.
_HOP_HEADERS = frozenset({"connection", "content-length", "transfer-encoding", "expect"})


class StoreRequest(BaseModel):
    """One request a client sent to the store."""

    method: str
    path: str
    query: dict[str, list[str]]
    #: The access key id that signed the request; empty for an unsigned one.
    access_key: str = ""

    def lists(self, prefix: str) -> bool:
        """Whether this lists the keys under `prefix`."""
        return self.method == "GET" and "list-type" in self.query and self.query.get("prefix", [""])[0] == prefix


#: S3's body for a 503 `ServiceUnavailable`.
_UNAVAILABLE = b"<?xml version='1.0' encoding='UTF-8'?><Error><Code>ServiceUnavailable</Code><Message>Service is unable to handle request.</Message></Error>"


class _Answer(BaseModel):
    """What the proxy answers each of `requests` with instead of forwarding it."""

    requests: Callable[[StoreRequest], bool]
    status: int
    reason: str
    body: bytes


class _Forwarding(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream: tuple[str, int]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.upstream = upstream
        self.lock = threading.Lock()
        self.seen: list[StoreRequest] = []
        #: The requests answered instead of forwarded, and with what; None forwards everything.
        self.answered_instead: _Answer | None = None

    def record(self, request: StoreRequest) -> None:
        """Keep `request`.

        Call it before the client is answered: afterwards the client may already have read `taken`, and its last requests
        would count towards whatever runs next.
        """
        with self.lock:
            self.seen.append(request)


class _Relaying(http.server.BaseHTTPRequestHandler):
    """Reads a request whole, relays it to an upstream store and answers with the store's answer."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the stdlib's signature
        return

    def _body(self) -> bytes:
        """The request's body, whole: pyarrow streams a multipart upload's part as a chunked body."""
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""
        body = bytearray()
        while size := int(self.rfile.readline().split(b";")[0].strip(), 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass
        return body.take_bytes()

    def _relay(self, upstream: tuple[str, int], path: str, *, body: bytes, headers: dict[str, str], answered: Callable[[], None] | None = None) -> None:
        """Relay this request to `upstream` at `path`, calling `answered` after the store answers and before the client is."""
        connection = http.client.HTTPConnection(*upstream, timeout=60)
        try:
            connection.request(self.command, path, body=body if body or self.command in ("PUT", "POST") else None, headers=headers)
            answer = connection.getresponse()
            data = answer.read()
        finally:
            connection.close()
        if answered is not None:
            answered()
        self.send_response_only(answer.status, answer.reason)
        for key, value in answer.getheaders():
            if key.lower() not in _HOP_HEADERS:
                self.send_header(key, value)
        self.send_header("Content-Length", answer.getheader("Content-Length", "0") if self.command == "HEAD" else str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


class _Handler(_Relaying):
    def _forward(self) -> None:
        forwarding = cast(_Forwarding, self.server)
        body = self._body()
        parsed = urllib.parse.urlsplit(self.path)
        signed = _CREDENTIAL.search(self.headers.get("Authorization", ""))
        request = StoreRequest(
            method=self.command,
            path=urllib.parse.unquote(parsed.path),
            query=urllib.parse.parse_qs(parsed.query),
            access_key=signed.group(1) if signed else "",
        )
        instead = forwarding.answered_instead
        if instead is not None and instead.requests(request):
            self._answer(instead)
            return
        headers = {key: value for key, value in self.headers.items() if key.lower() not in _HOP_HEADERS}
        self._relay(forwarding.upstream, self.path, body=body, headers=headers, answered=partial(forwarding.record, request))

    def _answer(self, answer: _Answer) -> None:
        self.send_response_only(answer.status, answer.reason)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(answer.body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(answer.body)

    do_GET = do_PUT = do_POST = do_HEAD = do_DELETE = _forward


class CountedStore:
    """The proxy's address and the requests it saw."""

    def __init__(self, server: _Forwarding) -> None:
        self._server = server

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def taken(self) -> list[StoreRequest]:
        """Every request forwarded since the last call, oldest first."""
        with self._server.lock:
            seen, self._server.seen = self._server.seen, []
        return seen

    @contextmanager
    def answering_unavailable(self, requests: Callable[[StoreRequest], bool]) -> Generator[None]:
        """During the block, answer 503 to each request `requests` selects, and forward the rest."""
        with self._answering(_Answer(requests=requests, status=503, reason="Service Unavailable", body=_UNAVAILABLE)):
            yield

    @contextmanager
    def _answering(self, answer: _Answer) -> Generator[None]:
        self._server.answered_instead = answer
        try:
            yield
        finally:
            self._server.answered_instead = None


@contextmanager
def counted(upstream_url: str) -> Generator[CountedStore]:
    """A counting proxy in front of the store at `upstream_url` (`http://host:port`), served during the block."""
    parsed = urllib.parse.urlsplit(upstream_url)
    server = _Forwarding((parsed.hostname or "127.0.0.1", parsed.port or 80))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield CountedStore(server)
    finally:
        server.shutdown()
        server.server_close()


class AwsProper(BaseModel):
    """How a client reaches `at_aws_proper`'s front: pyarrow's `proxy_options` and `tls_ca_file_path`."""

    model_config = {"frozen": True}

    proxy: str
    ca_file: str


class _Front(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, store: str, tls: ssl.SSLContext) -> None:
        super().__init__(("127.0.0.1", 0), _Tunnel)
        parsed = urllib.parse.urlsplit(store)
        self.store = (parsed.hostname or "127.0.0.1", parsed.port or 80)
        self.tls = tls


class _Tunnel(_Relaying):
    def do_CONNECT(self) -> None:
        """Accept the client's tunnel and answer inside it as the regional endpoint, over TLS."""
        self.send_response_only(200, "Connection Established")
        self.end_headers()
        self.wfile.flush()
        tunnel = cast(_Front, self.server).tls.wrap_socket(self.connection, server_side=True)
        self.connection, self.rfile, self.wfile = tunnel, tunnel.makefile("rb"), tunnel.makefile("wb")
        self.close_connection = False

    def _path_style(self) -> None:
        """Relay a request for `<bucket>.s3.<region>.amazonaws.com/<key>` to the store as `/<bucket>/<key>`."""
        front = cast(_Front, self.server)
        bucket = self.headers.get("Host", "").split(".s3.", 1)[0]
        headers = {key: value for key, value in self.headers.items() if key.lower() not in {*_HOP_HEADERS, "host"}}
        headers["Host"] = f"{front.store[0]}:{front.store[1]}"
        self._relay(front.store, f"/{bucket}{self.path}", body=self._body(), headers=headers)

    do_GET = do_PUT = do_POST = do_HEAD = do_DELETE = _path_style


def _regional_tls(directory: Path, region: str) -> tuple[ssl.SSLContext, Path]:
    """A server context for `*.s3.<region>.amazonaws.com`, and the file of the CA minted to sign it."""
    now = datetime.datetime.now(datetime.UTC)
    start, end = now - datetime.timedelta(hours=1), now + datetime.timedelta(hours=1)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "store front test CA")])
    ca = (
        x509.CertificateBuilder(
            issuer_name=ca_name,
            subject_name=ca_name,
            public_key=ca_key.public_key(),
            serial_number=x509.random_serial_number(),
            not_valid_before=start,
            not_valid_after=end,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    hosts = x509.SubjectAlternativeName([x509.DNSName(f"*.s3.{region}.amazonaws.com"), x509.DNSName(f"s3.{region}.amazonaws.com")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"s3.{region}.amazonaws.com")])
    leaf = (
        x509.CertificateBuilder(
            issuer_name=ca_name,
            subject_name=leaf_name,
            public_key=key.public_key(),
            serial_number=x509.random_serial_number(),
            not_valid_before=start,
            not_valid_after=end,
        )
        .add_extension(hosts, critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_file, chain, key_file = directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    chain.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) + ca.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(chain, key_file)
    return tls, ca_file


@contextmanager
def at_aws_proper(store: CountedStore, *, region: str = "us-east-1") -> Generator[AwsProper]:
    """A TLS front that answers as AWS's S3 endpoint in `region` and relays to `store`, for a client that names no endpoint.

    pyarrow 25's `S3FileSystem` ignores `AWS_ENDPOINT_URL`, `AWS_ENDPOINT_URL_S3` and `scheme` when it is given no
    endpoint, so the proxy and CA this yields are its only route to a local store.
    """
    with tempfile.TemporaryDirectory() as directory:
        tls, ca_file = _regional_tls(Path(directory), region)
        server = _Front(store.url, tls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield AwsProper(proxy=f"http://127.0.0.1:{server.server_address[1]}", ca_file=str(ca_file))
        finally:
            server.shutdown()
            server.server_close()
