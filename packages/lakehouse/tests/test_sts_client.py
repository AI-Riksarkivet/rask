"""The client that asks a store's STS for a short-lived credential."""

import ssl
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from botocore import UNSIGNED
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from lakehouse.storage.errors import StoreUnansweredError
from lakehouse.storage.store_session import WebIdentity, exchange
from tests.certificates import mint_ca, mint_server_certificate


_SECRET_KEY, _SESSION_TOKEN = "issued-secret-access-key", "issued-session-token"
_ISSUED = (
    '<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><AssumeRoleWithWebIdentityResult><Credentials>'
    f"<AccessKeyId>vended</AccessKeyId><SecretAccessKey>{_SECRET_KEY}</SecretAccessKey><SessionToken>{_SESSION_TOKEN}</SessionToken>"
    "<Expiration>2030-01-01T00:00:00Z</Expiration>"
    "</Credentials></AssumeRoleWithWebIdentityResult></AssumeRoleWithWebIdentityResponse>"
).encode()


class _Sts(BaseHTTPRequestHandler):
    """A store's STS, issuing one session to any token once the answers in `first` are given."""

    first: Iterator[tuple[int, bytes]] = iter(())

    def do_POST(self) -> None:
        status, body = next(self.first, (200, _ISSUED))
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the name the base class gives it
        """Quiet."""


@pytest.fixture
def private_sts(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A store's STS under a private CA: its address and that CA's file."""
    ca = mint_ca(tmp_path, "platform-ca")
    mint_server_certificate(ca, tmp_path, host="127.0.0.1")
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    with ThreadingHTTPServer(("127.0.0.1", 0), _Sts) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"https://127.0.0.1:{server.server_address[1]}", ca.certificate_file
        server.shutdown()


def test_the_sts_of_a_store_under_a_private_ca_is_trusted_as_the_store_is(private_sts: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """A store and its STS answer at one address, so the CA named for the store is its STS's too."""
    from lakehouse.storage.sts import sts_client

    endpoint, ca_file = private_sts
    monkeypatch.setenv("RASK_S3_CA_BUNDLE", str(ca_file))

    issued = sts_client(region="us-east-1", endpoint=endpoint).assume_role_with_web_identity(
        RoleArn="arn:aws:iam::000000000000:role/rask", RoleSessionName="vend", WebIdentityToken="token"
    )

    assert issued["Credentials"]["AccessKeyId"] == "vended"


@pytest.fixture
def identity_at(tmp_path: Path) -> Iterator[Callable[[int, bytes], WebIdentity]]:
    """An identity at an STS that gives one answer of the test's, then issues sessions."""
    token = tmp_path / "token"
    token.write_text("projected")
    with ExitStack() as servers:

        def start(status: int, body: bytes) -> WebIdentity:
            class _Answering(_Sts):
                first = iter([(status, body)])

            server = servers.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), _Answering))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.callback(server.shutdown)
            endpoint = f"http://127.0.0.1:{server.server_address[1]}"
            return WebIdentity(token_file=token, endpoint=endpoint, region="us-east-1", role_arn="arn:aws:iam::000000000000:role/rask")

        yield start


@pytest.fixture
def exported() -> Iterator[InMemorySpanExporter]:
    """The spans the process exports of its botocore calls, as `opentelemetry-instrument` has it do."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    BotocoreInstrumentor().instrument(tracer_provider=provider)
    yield exporter
    BotocoreInstrumentor().uninstrument()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="nothing"),
        pytest.param(b"<html><head><title>maintenance</title></head></html>", id="a-page"),
        pytest.param(_ISSUED[:-10], id="a-session-cut-short"),
        pytest.param(
            b"<AssumeRoleWithWebIdentityResponse><AssumeRoleWithWebIdentityResult/></AssumeRoleWithWebIdentityResponse>",
            id="a-document-without-credentials",
        ),
        pytest.param(
            b"<AssumeRoleWithWebIdentityResponse><AssumeRoleWithWebIdentityResult><Credentials></Credentials>"
            b"</AssumeRoleWithWebIdentityResult></AssumeRoleWithWebIdentityResponse>",
            id="empty-credentials",
        ),
        pytest.param(_ISSUED.replace(b"2030-01-01T00:00:00Z", b"soon"), id="an-expiry-that-is-no-time"),
    ],
)
def test_an_answer_that_holds_no_readable_session_is_no_answer_and_is_never_quoted(
    identity_at: Callable[[int, bytes], WebIdentity], exported: InMemorySpanExporter, body: bytes
) -> None:
    """A session cut short still holds its secret, and a trace records the error of the call as well as the log does."""
    with pytest.raises(StoreUnansweredError) as caught:
        exchange(identity_at(200, body), session_name="vend", duration_seconds=900)

    [span] = exported.get_finished_spans()
    told = {"traceback": "".join(traceback.format_exception(caught.value)), "span": span.to_json()}
    assert [(where, part) for where, text in told.items() for part in (_SECRET_KEY, _SESSION_TOKEN) if part in text] == []


def test_a_gateways_outage_in_plain_text_is_asked_again(identity_at: Callable[[int, bytes], WebIdentity]) -> None:
    issued = exchange(identity_at(503, b"no healthy upstream"), session_name="vend", duration_seconds=900)

    assert issued.key_pair.access_key_id == "vended"


def test_sts_client_carries_region_endpoint_and_timeouts_and_signs_nothing():
    """`AssumeRoleWithWebIdentity` is authenticated by the token in its body; the pod holds no key to sign with."""
    from lakehouse.storage.sts import sts_client

    client = sts_client(region="eu-north-1", endpoint="http://rustfs:9000")

    assert client.meta.region_name == "eu-north-1"
    assert client.meta.endpoint_url == "http://rustfs:9000"
    # botocore sets each option on the instance, where the stub's `Config` declares none of them.
    config = vars(client.meta.config)
    assert (config["connect_timeout"], config["read_timeout"]) == (5, 15)
    assert config["signature_version"] is UNSIGNED


def test_sts_client_defaults_to_the_aws_endpoint_when_none_is_given():
    from lakehouse.storage.sts import sts_client

    assert sts_client(region="us-east-1").meta.endpoint_url == "https://sts.us-east-1.amazonaws.com"
