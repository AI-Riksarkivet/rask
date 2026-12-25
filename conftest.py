"""The environment every suite runs in, and the identity and authorization servers any test may ask for.

What has to be set before a test module is imported is set at this module's own import: pytest loads the root conftest
before it collects, and runs the first fixture only after every test module is imported.
"""

import logging
import os
import pathlib
from collections.abc import Callable, Iterator, Mapping
from typing import Final

import pytest
import respx

from lakehouse.governed import fga_provision, fga_reads
from lakehouse.governed.secrets import SecretStore, SecretStoreSettings
from lakehouse.process.own_threads import ThreadSet
from tests.secret_store_double import SecretStoreDouble


pytest_plugins = ["pytester", "tests.postgres_fixtures", "tests.pool_metrics"]


#: The OTLP variables a CI harness may inject. Dagger sets the endpoint for its own telemetry, and an exporter aimed
#: there is refused and retries with backoff until the run hangs. A test may still set them itself.
_HARNESS_OTLP_VARS = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
)


def _strip_harness_otlp() -> None:
    """Drop every ambient OTLP variable."""
    for name in _HARNESS_OTLP_VARS:
        os.environ.pop(name, None)


# At import: a module that builds an exporter at module scope reads these during collection, before any fixture runs.
_strip_harness_otlp()


# A governed service refuses to boot with authentication off unless this acknowledges it, and most tests build an app with
# it off. Set at import because some apps are built during collection; `setdefault` leaves a value the caller set.
os.environ.setdefault("RASK_INSECURE_ALLOW_UNAUTHENTICATED", "true")

# `require_env_pair` refuses to sign with a static key pair nobody acknowledged. The suites boot services on one against
# moto or a local root; a test of the refusal deletes this variable.
os.environ.setdefault("RASK_INSECURE_ALLOW_STATIC_STORE_KEY", "true")


@pytest.fixture(scope="session", autouse=True)
def _no_harness_telemetry() -> None:
    """Strip again once collection is over: an app built during it may have read them back from a developer's `.env`.

    The values are not restored at teardown.
    """
    _strip_harness_otlp()


#: The doors whose callers read a projected token file, `RASK_<DOOR>_IDENTITY_TOKEN_FILE`.
PROJECTED_TOKEN_DOORS: Final = ("catalog", "lineage")


def _fail_on_an_unused_route(*, on: bool) -> None:
    """Set whether the bare `@respx.mock` fails a test that leaves one of its routes uncalled."""
    respx.mock._assert_all_called = on  # noqa: SLF001 — respx takes it only when a router is built, and this one is its own


# The bare `@respx.mock` is a module-level router that, unlike every other form, does not check that its routes were
# called, so a route for a call the code stopped making would pass. Do not write `@respx.mock(assert_all_called=...)`: it
# builds a new router, and `respx.post(...)` in the test body still registers on the global one. To assert that a call is
# not made, register no route for it, which raises on the call, or read `respx.calls`.
_fail_on_an_unused_route(on=True)


@pytest.fixture
def respx_allows_unused_routes() -> Iterator[None]:
    """Let a route go uncalled, for a test that registers one to prove it was not called, or which of several was."""
    _fail_on_an_unused_route(on=False)
    try:
        yield
    finally:
        _fail_on_an_unused_route(on=True)


@pytest.fixture(scope="module")
def moto_url() -> Iterator[str]:
    """A moto S3 server for one test module, for pylance and pyarrow: `mock_aws()` patches botocore, which their native
    S3 clients never go through.

    Its backends are process-global, so a second server would isolate nothing: a test names its buckets uniquely.
    """
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(port=0)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture(autouse=True)
def _lance_reads_commit_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test with Lance's auto-migration off, as a lakehouse process runs.

    Every app build sets this in the process environment for good, so without the fixture a test's setting would depend
    on whether an earlier test had built an app.
    """
    monkeypatch.setenv("LANCE_AUTO_MIGRATION", "false")


@pytest.fixture(autouse=True)
def off_schema_audit_records() -> Iterator[list[str]]:
    """Fail the test that made an audit record its action's schema does not hold, which a service only logs.

    A test that makes one on purpose asserts what the list holds and empties it.
    """
    found: list[str] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            found.append(f"{vars(record)['audit_action']}: {vars(record)['mismatch']}")

    operational = logging.getLogger("lakehouse.governed.audit")
    collector = _Collector(logging.ERROR)
    operational.addHandler(collector)
    yield found
    operational.removeHandler(collector)
    assert found == [], "audit records outside their action's model in lakehouse.governed.audit_records"


@pytest.fixture
def own_threads() -> Iterator[ThreadSet]:
    """The thread set a service's supervisor holds, for a test that builds what runs on it without one; closed after the
    test."""
    threads = ThreadSet("own")
    yield threads
    threads.close()


@pytest.fixture(autouse=True)
def _projected_identity_tokens(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test the token files the kubelet projects into a pod: one per door, the secret store's and the bus's.

    A call whose file is absent is not sent. The contents are not tokens: a test with a real verifier writes a minted one.
    """
    for door in PROJECTED_TOKEN_DOORS:
        path = tmp_path / f"projected-rask-{door}-token"
        path.write_text(f"projected-for-rask-{door}")
        monkeypatch.setenv(f"RASK_{door.upper()}_IDENTITY_TOKEN_FILE", str(path))
    store_token = tmp_path / "projected-secret-store-token"
    store_token.write_text("projected-for-the-secret-store")
    monkeypatch.setenv("RASK_SECRET_STORE_TOKEN_FILE", str(store_token))
    bus_token = tmp_path / "projected-bus-token"
    bus_token.write_text("projected-for-the-bus")
    monkeypatch.setenv("RASK_BUS_TOKEN_FILE", str(bus_token))


@pytest.fixture
def secret_store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[SecretStoreDouble]:
    """Configure the process for a secret store as the chart configures a pod, and answer as that store during the test.

    The process has no object-store key pair under it, as a pod has none: code that signs a store request needs the
    service's token and a session. A secret the test stored and nothing read fails the test, unless it takes
    `respx_allows_unused_routes`.
    """
    monkeypatch.setenv("RASK_SECRET_STORE_ADDR", SecretStoreDouble.ADDRESS)
    monkeypatch.setenv("RASK_SECRET_STORE_ROLE", SecretStoreDouble.ROLE)
    double = SecretStoreDouble()
    with double.router:
        yield double
    if "respx_allows_unused_routes" not in request.fixturenames:
        assert not double.unread(), f"the store held secrets this test never read: {double.unread()}"


@pytest.fixture
def secret_session(secret_store: SecretStoreDouble) -> Iterator[SecretStore]:
    """A session with the `secret_store` double, opened from the environment as a service's start opens its own."""
    del secret_store
    session = SecretStore(SecretStoreSettings())
    yield session
    session.close()


class ServiceAccountIssuer:
    """A Kubernetes service-account issuer on loopback, for the doors that verify projected service-account tokens.

    As a k3s API server with anonymous access off, it serves discovery and the key set only over TLS from a private CA
    and only to a bearer, so a verifier needs `fetch_token_file` and `ca_file`. `fetches` lists the paths asked for.
    """

    def __init__(self, directory: pathlib.Path) -> None:
        import datetime
        import http.server
        import ipaddress
        import json
        import secrets
        import ssl
        import threading

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        self._signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "test-sa-key"
        numbers = self._signing_key.public_key().public_numbers()

        def b64(value: int) -> str:
            import base64

            return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()

        jwks = {"keys": [{"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256", "n": b64(numbers.n), "e": b64(numbers.e)}]}
        self.fetch_token = secrets.token_urlsafe(24)
        self.fetch_token_file = directory / "fetch-token"
        self.fetch_token_file.write_text(self.fetch_token)

        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.UTC)
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-sa-issuer-ca")])
        ca = (
            x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .sign(ca_key, hashes.SHA256())
        )  # fmt: skip
        server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        server_cert = (
            x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])).issuer_name(ca_name)
            .public_key(server_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )  # fmt: skip
        self.ca_file = directory / "ca.crt"
        self.ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        chain = directory / "server.pem"
        chain.write_bytes(
            server_cert.public_bytes(serialization.Encoding.PEM)
            + server_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )

        issuer_ref: dict[str, str] = {}
        demanded = f"Bearer {self.fetch_token}"
        self.fetches: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self_outer.fetches.append(self.path)
                if self.headers.get("Authorization") != demanded:
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/.well-known/openid-configuration":
                    body = {
                        "issuer": issuer_ref["issuer"],
                        "jwks_uri": f"{issuer_ref['issuer']}/openid/v1/jwks",
                        "id_token_signing_alg_values_supported": ["RS256"],
                    }
                elif self.path == "/openid/v1/jwks":
                    body = jwks
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self_outer = self
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(chain)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.issuer = issuer_ref["issuer"] = f"https://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def mint(self, sa: str, *, audience: str, namespace: str = "default", ttl: int = 600, issued_at: int | None = None) -> str:
        """A projected token for `namespace/sa`, with the claims a k3s kubelet's token carries."""
        import time
        import uuid

        import jwt

        iat = int(time.time()) if issued_at is None else issued_at
        claims = {
            "iss": self.issuer,
            "sub": f"system:serviceaccount:{namespace}:{sa}",
            "aud": [audience],
            "iat": iat,
            "nbf": iat,
            "exp": iat + ttl,
            "jti": str(uuid.uuid4()),
            "kubernetes.io": {"namespace": namespace, "serviceaccount": {"name": sa, "uid": str(uuid.uuid4())}},
        }
        return jwt.encode(claims, self._signing_key, algorithm="RS256", headers={"kid": self.kid})

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(scope="session")
def sa_issuer(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ServiceAccountIssuer]:
    """One loopback service-account issuer per worker."""
    issuer = ServiceAccountIssuer(tmp_path_factory.mktemp("sa-issuer"))
    yield issuer
    issuer.close()


def dex_subject(user_id: str, connector: str) -> str:
    """Dex's `sub`: the unpadded base64url of the protobuf `IDTokenSubject{user_id = 1, conn_id = 2}`."""
    import base64

    def varint(value: int) -> bytes:
        out = bytearray()
        while True:
            low, value = value & 0x7F, value >> 7
            out.append(low | (0x80 if value else 0))
            if not value:
                return out.take_bytes()

    def field(number: int, text: str) -> bytes:
        raw = text.encode()
        return varint(number << 3 | 2) + varint(len(raw)) + raw

    # proto3 leaves an empty string out, as Dex's encoder does: a client signed in for itself has no connector.
    return base64.urlsafe_b64encode(field(1, user_id) + (field(2, connector) if connector else b"")).rstrip(b"=").decode()


class _LoopbackIssuer:
    """An OpenID provider on loopback. It serves plain HTTP, so a verifier needs `allow_insecure` to read it."""

    kid = "test-loopback-key"

    def __init__(self) -> None:
        import base64
        import http.server
        import json
        import threading

        from cryptography.hazmat.primitives.asymmetric import rsa

        self._signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self._signing_key.public_key().public_numbers()

        def b64(value: int) -> str:
            return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()

        jwks = {"keys": [{"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256", "n": b64(numbers.n), "e": b64(numbers.e)}]}
        issuer_ref: dict[str, str] = {}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/.well-known/openid-configuration":
                    body: object = {
                        "issuer": issuer_ref["issuer"],
                        "jwks_uri": f"{issuer_ref['issuer']}/keys",
                        "id_token_signing_alg_values_supported": ["RS256"],
                    }
                elif self.path == "/keys":
                    body = jwks
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — stdlib's own parameter name
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.issuer = issuer_ref["issuer"] = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def sign(self, claims: dict[str, object]) -> str:
        """`claims` as a token this issuer signed."""
        import jwt

        return jwt.encode(claims, self._signing_key, algorithm="RS256", headers={"kid": self.kid})

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class DexIssuer(_LoopbackIssuer):
    """A Dex issuer on loopback. `sub` is `dex_subject`, so a renamed connector changes it for the same user."""

    def mint(
        self,
        user_id: str,
        *,
        connector: str,
        audience: str,
        federated: bool = True,
        azp: str | None = None,
        ttl: int = 600,
        claims: Mapping[str, object] | None = None,
    ) -> str:
        """The token Dex issues `user_id` of `connector`.

        Args:
            federated: Whether the client asked for the scope `federated:id`, which adds `federated_claims`.
            azp: The client that asked for a token of another audience.
            claims: Profile claims the connector reports, over the defaults.
        """
        import time

        now = int(time.time())
        signed: dict[str, object] = {
            "iss": self.issuer,
            "sub": dex_subject(user_id, connector),
            "aud": audience,
            "iat": now,
            "exp": now + ttl,
            "email": f"{user_id}@example.com",
            "email_verified": True,
            **(claims or {}),
        }
        if federated:
            signed["federated_claims"] = {"connector_id": connector, "user_id": user_id}
        if azp is not None:
            signed["azp"] = azp
        return self.sign(signed)

    def mint_client(self, client_id: str, *, audience: str, ttl: int = 600) -> str:
        """The token Dex v2.46 issues a client signed in for itself with the client-credentials grant.

        Its connector is empty, `aud` holds the audience and the client, and it carries no `federated_claims`, because
        Dex refuses `federated:id` on this grant.
        """
        import time

        now = int(time.time())
        claims: dict[str, object] = {
            "iss": self.issuer,
            "sub": dex_subject(client_id, ""),
            "aud": [audience, client_id],
            "azp": client_id,
            "iat": now,
            "exp": now + ttl,
        }
        return self.sign(claims)


@pytest.fixture(scope="session")
def dex_issuer() -> Iterator[DexIssuer]:
    """One loopback Dex per worker."""
    issuer = DexIssuer()
    yield issuer
    issuer.close()


class OidcIssuer(_LoopbackIssuer):
    """An OpenID provider on loopback that is not Dex, issuing only the claims OpenID Connect and RFC 9068 define."""

    def mint(self, sub: str, *, audience: str, ttl: int = 600, **extra: object) -> str:
        """The token this provider issues the person `sub` for `audience`, carrying `extra` besides."""
        import time

        now = int(time.time())
        return self.sign({"iss": self.issuer, "sub": sub, "aud": audience, "iat": now, "exp": now + ttl, **extra})

    def mint_client(self, client_id: str, *, audience: str, ttl: int = 600) -> str:
        """The token of a client signed in for itself: `sub` and `client_id` both name it (RFC 9068 § 2.2)."""
        return self.mint(client_id, audience=audience, ttl=ttl, client_id=client_id)


@pytest.fixture(scope="session")
def oidc_issuer() -> Iterator[OidcIssuer]:
    """One loopback OpenID provider per worker that is not Dex."""
    issuer = OidcIssuer()
    yield issuer
    issuer.close()


def _crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _nkey(prefix: bytes, raw: bytes) -> str:
    import base64

    body = prefix + raw
    return base64.b32encode(body + _crc16_xmodem(body).to_bytes(2, "little")).decode().rstrip("=")


#: The `_schemaURL` of the signature facet: the schema at this version names `canon` 2.
_SIGNATURE_FACET_SCHEMA = "urn:rask:facets:2.0.0:RaskSignatureRunFacet.json"


class EventSigner:
    """An Ed25519 identity that signs events, for tests of the doors that verify them.

    It is written from the wire format and imports nothing of `lakehouse.events.signing`, so a verifier that agrees only
    with rask's own signer fails here. The signed bytes are the RFC 8785 form of the whole event with only the facet's
    `signature` member left out, which is what `canon` 2 names.
    """

    def __init__(self, identity: str) -> None:
        import hashlib

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.identity = identity
        self._key = Ed25519PrivateKey.generate()
        raw_public = self._key.public_key().public_bytes_raw()
        self.seed = _nkey(bytes([(18 << 3) | ((20 << 3) >> 5), ((20 << 3) & 31) << 3]), self._key.private_bytes_raw())
        self.public = _nkey(bytes([20 << 3]), raw_public)
        self.kid = hashlib.sha256(raw_public).hexdigest()[:16]

    def sign(self, event: dict, *, on_behalf_of: str | None = None, identity: str | None = None) -> dict:
        """The event with a `rask_signature` facet on its run facets (a RunEvent) or dataset facets (a DatasetEvent)."""
        import copy

        signed = copy.deepcopy(event)
        bag = signed["run"] if "run" in signed else signed["dataset"]
        return self._attach(signed, bag.setdefault("facets", {}), on_behalf_of=on_behalf_of, identity=identity)

    def sign_control(self, envelope: dict, *, on_behalf_of: str | None = None, identity: str | None = None) -> dict:
        """The control event with a top-level `rask_signature`, also for an actor rask's own signer refuses to sign for."""
        import copy

        signed = copy.deepcopy(envelope)
        return self._attach(signed, signed, on_behalf_of=on_behalf_of, identity=identity)

    def _attach(self, signed: dict, holder: dict, *, on_behalf_of: str | None, identity: str | None) -> dict:
        """Put the facet in `holder`, a member of `signed`, and sign the whole of `signed` as it then stands."""
        import base64

        facet: dict[str, object] = {
            "_producer": "urn:rask:lakehouse",
            "_schemaURL": _SIGNATURE_FACET_SCHEMA,
            "alg": "Ed25519",
            "canon": 2,
            "kid": self.kid,
            "identity": identity or self.identity,
        }
        if on_behalf_of is not None:
            facet["onBehalfOf"] = on_behalf_of
        holder["rask_signature"] = facet
        import rfc8785

        facet["signature"] = base64.urlsafe_b64encode(self._key.sign(rfc8785.dumps(signed))).decode().rstrip("=")
        return signed


@pytest.fixture
def event_signer() -> type[EventSigner]:
    """The signing-identity factory: `event_signer("service-catalog")` mints a new key pair on each call."""
    return EventSigner


#: The caches outlast any test, as a platform's OpenFGA may run them: a read that does not ask for `HIGHER_CONSISTENCY`
#: gets the answer from before a revoke, so a test that revokes and reads again proves the read asked for a fresh one.
_IN_MEMORY_WITH_CACHES: Final = (
    "--datastore-engine=memory",
    "--check-query-cache-enabled",
    "--check-query-cache-ttl=1h",
    "--check-iterator-cache-enabled",
    "--check-iterator-cache-ttl=1h",
    "--list-objects-iterator-cache-enabled",
    "--list-objects-iterator-cache-ttl=1h",
)


class OpenFgaServer:
    """The pinned OpenFGA server on two loopback ports of its own."""

    def __init__(self, binary: str, log_dir: pathlib.Path, *, flags: tuple[str, ...] = (), settings: Mapping[str, str] | None = None) -> None:
        """Start the server and wait until it is healthy.

        Args:
            flags: Its command-line flags; `_IN_MEMORY_WITH_CACHES` when empty.
            settings: `OPENFGA_*` environment variables, which a flag overrides.

        Raises:
            RuntimeError: Three attempts failed. Each takes new ports, since another worker may take a free one first.
        """
        import socket
        import subprocess
        import time

        import httpx

        def free_port() -> int:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                return int(probe.getsockname()[1])

        failures: list[str] = []
        for attempt in range(3):
            http_port, grpc_port = free_port(), free_port()
            # A file, because nobody reads the running server's output and a full pipe would block it. Its log is on stdout.
            log = log_dir / f"openfga-{attempt}.log"
            with log.open("wb") as output:
                process = subprocess.Popen(  # noqa: S603 - argv is a literal around the pinned binary the fixture resolved
                    [
                        binary,
                        "run",
                        f"--http-addr=127.0.0.1:{http_port}",
                        f"--grpc-addr=127.0.0.1:{grpc_port}",
                        "--playground-enabled=false",
                        "--metrics-enabled=false",
                        "--log-level=warn",
                        *(flags or _IN_MEMORY_WITH_CACHES),
                    ],
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, **(settings or {})},
                )
            url = f"http://127.0.0.1:{http_port}"
            deadline = time.monotonic() + 30
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                        self._process, self.url = process, url
                        return
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            process.kill()
            process.wait(timeout=10)
            failures.append(log.read_text(errors="replace")[-2000:] or f"no /healthz answer at {url} within 30 s")
        raise RuntimeError(f"OpenFGA did not start: {failures}")

    def close(self) -> None:
        self._process.terminate()
        self._process.wait(timeout=10)


def _openfga_binary() -> str:
    """The pinned OpenFGA server binary, failing the test when the lane has none."""
    import shutil

    binary = shutil.which("openfga") or str(pathlib.Path(__file__).parent / ".localbin" / "openfga")
    if not os.access(binary, os.X_OK):
        pytest.fail(f"no OpenFGA server binary on PATH or at {binary}: `make openfga` exports the pinned one")
    return binary


@pytest.fixture(scope="session")
def openfga(tmp_path_factory: pytest.TempPathFactory) -> Iterator[OpenFgaServer]:
    """One OpenFGA per worker; a test takes a store of its own on it with `openfga_store`."""
    server = OpenFgaServer(_openfga_binary(), tmp_path_factory.mktemp("openfga"))
    yield server
    server.close()


@pytest.fixture
def openfga_logging_requests(tmp_path: pathlib.Path) -> Iterator[OpenFgaStore]:
    """A store on an OpenFGA with no caches, which logs each request and its datastore reads as JSON to `tmp_path`'s `openfga-*.log`."""
    server = OpenFgaServer(_openfga_binary(), tmp_path, flags=("--datastore-engine=memory", "--log-level=info", "--log-format=json"))
    yield OpenFgaStore(server.url)
    server.close()


@pytest.fixture
def openfga_on_postgres(tmp_path: pathlib.Path) -> Iterator[Callable[[str, Mapping[str, str]], OpenFgaStore]]:
    """A callable that migrates the Postgres database at a URL, starts OpenFGA on it with the given `OPENFGA_*` settings
    and returns a fresh store. Every server it started is stopped at teardown.

    For a claim about a deployment's own settings, such as the datastore pool, which the in-memory `openfga` has not.
    """
    import subprocess

    binary = _openfga_binary()
    started: list[OpenFgaServer] = []

    def _start(database_url: str, settings: Mapping[str, str]) -> OpenFgaStore:
        datastore = ("--datastore-engine=postgres", f"--datastore-uri={database_url}")
        subprocess.run([binary, "migrate", *datastore], check=True, capture_output=True)  # noqa: S603 - the pinned binary
        server = OpenFgaServer(binary, tmp_path, flags=datastore, settings=settings)
        started.append(server)
        return OpenFgaStore(server.url)

    yield _start
    for server in started:
        server.close()


class OpenFgaStore:
    """A fresh store on an OpenFGA, holding the bundled model as the catalog writes it."""

    def __init__(self, url: str) -> None:
        import asyncio
        import uuid
        from contextlib import nullcontext

        self.url = url
        # `nullcontext`: this process is the store's only creator, so its creation needs no lock.
        threads = ThreadSet("own")
        try:
            provisioned = fga_provision.provision(  # noqa: TID251
                url, token_file=None, threads=threads, store_work=nullcontext, store_name=f"test-{uuid.uuid4().hex}"
            )
            self.store_id, self.model_id = asyncio.run(provisioned)
        finally:
            threads.close()

    def write(self, *tuples: tuple[str, str, str]) -> None:
        """Write `(user, relation, object)` tuples straight to the store, past every door."""
        import asyncio

        from openfga_sdk.client.models import ClientTuple, ClientWriteRequest

        async def _write() -> None:
            async with fga_provision.make_client(self.url, self.store_id, self.model_id, token_file=None) as client:
                # OpenFGA takes at most 100 tuples in one write (`maxTuplesPerWrite`).
                for start in range(0, len(tuples), 100):
                    batch = tuples[start : start + 100]
                    await client.write(ClientWriteRequest(writes=[ClientTuple(user=u, relation=r, object=o) for u, r, o in batch]))

        asyncio.run(_write())

    def delete(self, *tuples: tuple[str, str, str]) -> None:
        """Delete `(user, relation, object)` tuples straight from the store, past every door."""
        import asyncio

        from openfga_sdk.client.models import ClientTuple, ClientWriteRequest

        async def _delete() -> None:
            async with fga_provision.make_client(self.url, self.store_id, self.model_id, token_file=None) as client:
                await client.write(ClientWriteRequest(deletes=[ClientTuple(user=u, relation=r, object=o) for u, r, o in tuples]))

        asyncio.run(_delete())

    def tuples(self) -> set[tuple[str, str, str]]:
        """Every `(user, relation, object)` the store holds."""
        import asyncio

        async def _read() -> set[tuple[str, str, str]]:
            held: set[tuple[str, str, str]] = set()
            token: str | None = None
            async with fga_provision.make_client(self.url, self.store_id, self.model_id, token_file=None) as client:
                while True:
                    page, token = await fga_reads.read_tuples(client, continuation_token=token)
                    held |= {(str(t.user), str(t.relation), str(t.object)) for t in page}
                    if not token:
                        return held

        return asyncio.run(_read())


@pytest.fixture
def openfga_store(openfga: OpenFgaServer) -> OpenFgaStore:
    """A store of this test's own on the worker's OpenFGA."""
    return OpenFgaStore(openfga.url)
