"""Root conftest — make the suite hermetic against the HARNESS's own environment.

Its first rule exists because of a measured failure rather than a principle.

THE FAILURE. `dagger call test` would not finish: two runs were abandoned, one at 22 minutes and one
at 56, with the pytest worker sitting in `wchan=hrtimer_nanosleep` at ~1.7% CPU. It was not slow, it
was asleep. Dagger injects `OTEL_EXPORTER_OTLP_ENDPOINT` into every container it runs, for its OWN
telemetry — so any code that opts into OpenTelemetry by looking for that variable wired a live
exporter aimed at Dagger's collector, which rejects application metrics (`unknown aggregation from
pb`, in the engine's own log), and the SDK then retried with exponential backoff. Every app any test
built paid for it.

No rask app builds an exporter itself (the deployed services run under `opentelemetry-instrument`).
The strip stays because the variable is the HARNESS's, not the suite's: any library that
configures an exporter from `OTEL_EXPORTER_OTLP_*` at import would aim it at Dagger's collector, and
the environment is wrong for the whole session.

Hence: strip the ambient OTLP variables ONCE, for the session, before anything imports. This is the
same instinct as the config-isolation fixtures the per-directory conftests already use ("`create_app`
calls `load_dotenv`, so the suite pins env to stay hermetic") — one scope up, against a variable no
test sets and no test should inherit.

**"BEFORE ANYTHING IMPORTS" IS THE LOAD-BEARING WORD, AND THE FIRST VERSION DID NOT ACHIEVE IT.** The
strip lived only in the session-scoped autouse fixture below, and a session fixture runs on the FIRST
TEST — long after collection has imported every test module, and therefore long after any module-scope
exporter has already been built. The variable was removed from an environment nothing was
going to read again. That is why the strip now also happens at this module's own import (see
`_strip_harness_otlp()` below the constant), which pytest performs before collection begins, and why
`tests/unit/test_conftest_otlp_strip.py` drives a real subprocess to prove the ordering rather than
asserting it from a comment.

WHAT THIS DELIBERATELY DOES NOT DO: it does not stop a test setting the variable itself.
`monkeypatch.setenv` still works and is still honoured. Removing the ambient value
at session start and letting a test opt back in per-case is exactly the distinction between "the
harness leaked into the run" and "this test is exercising the enabled path".
"""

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


#: `tests.postgres_fixtures` serves `postgres` and `postgres_database` to every suite; `pytester` lets a test run a pytest
#: session of its own against a fixture, as the Postgres fixture's own test does.
pytest_plugins = ["pytester", "tests.postgres_fixtures", "tests.pool_metrics"]


#: The OTLP variables a CI harness may inject. `OTEL_EXPORTER_OTLP_ENDPOINT` is the one Dagger sets
#: and the one the OTLP exporters fall back on; the signal-specific overrides and the headers are
#: removed with it so a partially-stripped environment cannot produce a half-configured exporter,
#: which is harder to diagnose than either extreme.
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
    """Drop every ambient OTLP variable. Idempotent, and safe to call more than once."""
    for name in _HARNESS_OTLP_VARS:
        os.environ.pop(name, None)


# ── AT IMPORT, and this is the whole point ────────────────────────────────────────────────────────
# The first version of this file did the strip in the session fixture below and nowhere else, which
# does not work for the case it was written for. pytest's order is: load the rootdir conftest →
# COLLECT (which IMPORTS every test module) → run the first test (which is when a session-scoped
# autouse fixture finally executes). The damage this guards against is done at IMPORT: a module that
# wires an exporter at module scope has read the environment by the time any fixture runs, and
# stripping the variable afterwards cannot un-wire it.
#
# Measured, not reasoned: with the strip in the fixture alone, a module collected under an injected
# `OTEL_EXPORTER_OTLP_ENDPOINT` still saw the variable set at module scope. Moved here, it
# sees `None`. A conftest at the rootdir is imported before collection begins, which is early enough.
_strip_harness_otlp()


# ── THE HARNESS IS A SERVICE RUN OUTSIDE THE CHART, AND IT SAYS SO ────────────────────────────────
# `assert_authentication_configured` refuses to boot a governed service whose authentication is off
# with nobody having acknowledged it (Q17-6 / §F2-2): "off because I meant it" and "off because
# nothing set it" are indistinguishable, and only the second is a vulnerability. A test harness is
# squarely the first — hundreds of integration tests build a real catalog app with `RASK_OIDC_ENABLED`
# unset ON PURPOSE, to exercise routing, identifier parsing and error mapping rather than auth.
#
# Declaring it here is what makes the control mean something. The alternative considered and rejected
# was exempting tests inside the assertion itself, which would leave the estate's own suites proving
# the behaviour of a path no deployment can take.
#
# AT IMPORT, for the same reason the OTLP strip is: apps are built at MODULE scope during collection,
# long before any fixture runs. `setdefault` rather than an assignment, so a test that wants the
# refusal — or wants auth genuinely ON — still decides for itself; the suite proving this guard
# depends on exactly that.
os.environ.setdefault("RASK_INSECURE_ALLOW_UNAUTHENTICATED", "true")

# THE SAME DECLARATION, for the store identity. `require_env_pair` refuses to sign with a static key pair nobody
# acknowledged, since a deployment's store identity is its ServiceAccount token. The suites boot services on a pair
# against moto or a local root ON PURPOSE, projecting no token; the guard's own test `delenv`s this to see the refusal.
os.environ.setdefault("RASK_INSECURE_ALLOW_STATIC_STORE_KEY", "true")


@pytest.fixture(scope="session", autouse=True)
def _no_harness_telemetry() -> None:
    """Re-strip once for the session, AFTER every conftest and plugin has had its turn.

    Kept alongside the import-time call rather than replaced by it, because they close different
    holes. The import-time call is the one that matters and is the one that was missing. This one
    catches a re-introduction: the per-directory conftests build real apps, `create_app` calls
    `load_dotenv()`, and a `.env` on a developer box naming an OTLP endpoint would put the variable
    back after this module was imported.

    Not restored afterwards, on purpose. The values belong to the harness, nothing in the suite reads
    them once removed, and putting them back at teardown would only re-arm the exporter while pytest
    is still writing its report.
    """
    _strip_harness_otlp()


# -- THE PROCESS-GLOBAL STATE THE LAKEHOUSE KEEPS, RESET PER TEST --
# Each fixture below guards state a lakehouse module keeps across a process: every test gets its own cache of
# secret-store reads, no session with a secret store, and the token files a pod's kubelet projects, and respx's bare
# `@respx.mock` is strict.

#: The doors whose callers read a projected token file, `RASK_<DOOR>_IDENTITY_TOKEN_FILE`.
PROJECTED_TOKEN_DOORS: Final = ("catalog", "lineage")


# respx's own default is strict (`MockRouter.__init__` takes assert_all_called=True), and that holds for the
# `respx_mock` fixture and the called decorator form, but the bare `@respx.mock` is a module-level router built with
# `_assert_all_called = False`, so a route registered for a call the code no longer makes passes silently. Measured
# when first switched on in this repository: 17 of 227 tests across 16 respx files went red, thirteen of them mocking a
# namespace-create the cascade never makes and the real catalog answers 400. Flipping the one instance covers every
# bare use; `@respx.mock(assert_all_called=...)` would build a new router, and a module-level `respx.post(...)` in the
# test body would then register on the global one. To assert a call is not made, register no route for it
# (`assert_all_mocked` already raises on an unregistered call) or assert over `respx.calls`.
respx.mock._assert_all_called = True


@pytest.fixture
def respx_allows_unused_routes() -> Iterator[None]:
    """Opt out of the strict default, for a test whose uncalled route is the point.

    A dead route (the code stopped making the call) is what the default catches. A negative route is registered so the
    test can prove it was not called, or which subset fired, and deleting it would delete the proof: taking this
    fixture declares a test of the second kind. A fixture rather than a decorator argument, because
    `@respx.mock(assert_all_called=False)` builds a new router and module-level `respx.get(...)` in the body would
    register on the global one.
    """
    respx.mock._assert_all_called = False
    try:
        yield
    finally:
        respx.mock._assert_all_called = True


@pytest.fixture(scope="module")
def moto_url() -> Iterator[str]:
    """A moto S3 server for one test module, for pylance and pyarrow: ``mock_aws()`` patches botocore, which their native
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
    """Run each test as a lakehouse process runs, with Lance's auto-migration off.

    Every app build writes the switch into the process environment for good (`lakehouse.service_app.factory`), so without this a
    test ran with it off or with Lance's default by whether an app had been built before it. The fixture sets it for
    the test and restores the environment at teardown, whatever a build wrote.
    """
    monkeypatch.setenv("LANCE_AUTO_MIGRATION", "false")


@pytest.fixture
def own_threads() -> Iterator[ThreadSet]:
    """The process's own thread set, as a service's supervisor holds it (`lakehouse.process.supervision.Supervisor.threads`),
    for a test that builds what runs on it without a supervisor; ended after the test."""
    threads = ThreadSet("own")
    yield threads
    threads.close()


@pytest.fixture(autouse=True)
def _projected_identity_tokens(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test the token files the kubelet projects into a pod: one per door ([[LH-220]]), and the secret store's.

    A service authenticates to the catalog's and lineage's doors with the token projected for that audience, read
    afresh on every call, and a call whose file is absent is not sent; it logs in to its secret store with the token
    projected for the store's audience, read at each login. So a test that drives such a call reads a file the way the
    pod does, at the path the settings name. The contents are opaque: the door under test is a double, or a real
    verifier minted its own token.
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
    """Configure this test's process for a secret store, as the chart's env configures a pod, and answer that store for
    the length of the test. The projected token the process logs in with is `_projected_identity_tokens`'s.

    A process under it is handed no key pair, as a pod is (`lakehouse.storage.store_session.key_pair_in_force`): a test whose
    code signs an object-store request here projects the service's token and holds or exchanges its session.

    STRICT, as a bare `@respx.mock` is: a secret the test had the store hold and nothing read fails the test, unless it
    takes `respx_allows_unused_routes`.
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
    """This test's process's session with the `secret_store` double, opened from the environment that fixture sets as a
    service's start opens its own (`lakehouse.governed.secrets.secret_store_session`), and closed after the test."""
    del secret_store
    session = SecretStore(SecretStoreSettings())
    yield session
    session.close()


class ServiceAccountIssuer:
    """A Kubernetes service-account issuer on loopback, for the doors that verify projected SA tokens ([[LH-220]]).

    It answers as the k3s API server does, measured 2026-10-02 (the LH-220 P5.3 probes): discovery and the key set
    are served only over TLS from a private CA and only to a bearer (`--anonymous-auth=false` answers 401 to an
    anonymous fetch), and a token names `system:serviceaccount:<namespace>:<sa>` as its `sub`. So a verifier that
    reaches it has carried both the fetch credential and the CA, as it must in the cluster.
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
        """A projected token for `namespace/sa`, shaped as the kubelet's are (claims measured on k3s 2026-10-02)."""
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
    """One loopback service-account issuer per worker; read-only, so session scope holds."""
    issuer = ServiceAccountIssuer(tmp_path_factory.mktemp("sa-issuer"))
    yield issuer
    issuer.close()


def dex_subject(user_id: str, connector: str) -> str:
    """Dex's own `sub`: the base64url of the protobuf `IDTokenSubject{user_id = 1, conn_id = 2}`, unpadded.

    Measured on the dev Dex v2.42.0 (2026-10-16): alice (`08a8684b-…`, connector `local`) is
    `CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0NjYSBWxvY2Fs`, which this reproduces. The connector is part of it.
    """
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
    """An OpenID provider on loopback: its discovery document and key set over plain HTTP to anyone, so a verifier reaches
    it with `allow_insecure`, and a signer of the tokens it issues."""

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
    """A Dex issuer on loopback, answering as the dev Dex v2.42.0 does ([[LH-063]]).

    Measured 2026-10-16 on the dev Dex's password grant: with `federated:id` in the scope, the id token and the access
    token both carry `federated_claims: {connector_id, user_id}`; without it, neither does. `sub` is `dex_subject`, so a
    renamed connector changes it for the same user. Discovery and the key set are plain HTTP to anyone, as the dev Dex
    serves them.
    """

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
        """The token Dex issues `user_id` of `connector`, with `federated_claims` when the client asked for `federated:id`.

        `azp` names the client a token issued for another audience was asked by, as Dex sets it then; `claims` are the
        profile claims the upstream connector reports (`name`, `email`, ...), over the ones it reports by default.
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
        """The token Dex v2.46 issues a confidential client signing in for itself with the client-credentials grant.

        Its claims are the client's own (`UserID = client.ID`) under the empty connector id, so `sub` is `dex_subject` of
        the client id and no connector; asked for another audience (`audience:server:client_id:<audience>`), `aud` holds
        that audience and the client, and `azp` names the client; `federated:id` is refused on the grant, so no
        `federated_claims` (dex v2.46.1 `server/grants/clientcredentials.go`, `server/tokens/issuer.go`).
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
    """One loopback Dex per worker; read-only, so session scope holds."""
    issuer = DexIssuer()
    yield issuer
    issuer.close()


class OidcIssuer(_LoopbackIssuer):
    """An OpenID provider on loopback that is not Dex, issuing only what OpenID Connect and RFC 9068 define ([[XC-214]]).

    A person's token names them by `sub` alone (OpenID Connect Core 1.0 § 2: unique and never reassigned within the
    issuer), with whatever other claims the provider adds; a client signed in for itself with the client-credentials grant
    carries `client_id` and a `sub` that is the client's identifier (RFC 9068 § 2.2).
    """

    def mint(self, sub: str, *, audience: str, ttl: int = 600, **extra: object) -> str:
        """The token this provider issues the person `sub` for `audience`, carrying `extra` besides."""
        import time

        now = int(time.time())
        return self.sign({"iss": self.issuer, "sub": sub, "aud": audience, "iat": now, "exp": now + ttl, **extra})

    def mint_client(self, client_id: str, *, audience: str, ttl: int = 600) -> str:
        """The access token this provider issues the client `client_id` signed in for itself (RFC 9068 § 2.2)."""
        return self.mint(client_id, audience=audience, ttl=ttl, client_id=client_id)


@pytest.fixture(scope="session")
def oidc_issuer() -> Iterator[OidcIssuer]:
    """One loopback OpenID provider per worker that is not Dex; read-only, so session scope holds."""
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


def canon_1(value: object) -> bytes:
    """The LH-064 contract's canonical bytes, written from the contract and not imported from `lakehouse.events.signing`."""
    import json
    import math

    def normal(v: object) -> object:
        if v is None or isinstance(v, str) or type(v) is bool:
            return v
        if type(v) is int:
            if abs(v) > 2**53 - 1:
                raise ValueError("an int beyond 2^53-1 has no canonical form")
            return v
        if type(v) is float:
            if not math.isfinite(v):
                raise ValueError("a non-finite float has no canonical form")
            return int(v) if v.is_integer() and abs(v) < 2**53 else v
        if isinstance(v, dict):
            return {str(k): normal(x) for k, x in v.items()}
        if isinstance(v, list):
            return [normal(x) for x in v]
        raise ValueError(f"no canonical form for {type(v).__name__}")

    return json.dumps(normal(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


#: The `_schemaURL` of the signature facet under each canonicalization: the schema at a version names one `canon`.
_SIGNATURE_FACET_SCHEMAS = {
    1: "urn:rask:facets:1.0.0:RaskSignatureRunFacet.json",
    2: "urn:rask:facets:2.0.0:RaskSignatureRunFacet.json",
}


class EventSigner:
    """An Ed25519 signing identity in the LH-064 wire format, for tests of the doors that verify it ([[LH-064]]).

    Built from the contract alone (NKEY-encoded keys, the canonical form `canon` names, a 16-hex kid, the `rask_signature`
    facet with only its `signature` member left out of the signed bytes), never from `lakehouse.events.signing`, so a door
    test checks conformance to the wire format instead of agreeing with the code it tests. Canon 2 is RFC 8785 through
    `rfc8785`, and canon 1 the CPython profile above, which an event still stored was signed under. A control event
    ([[XC-078]]) has no facet bag: `sign_control` puts the same facet at the top level of the flat envelope.
    """

    def __init__(self, identity: str, *, canon: int = 2) -> None:
        import hashlib

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.identity = identity
        self.canon = canon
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
        """The control event with a top-level `rask_signature` member, whatever its actor: a test may sign what the kit refuses to."""
        import copy

        signed = copy.deepcopy(envelope)
        return self._attach(signed, signed, on_behalf_of=on_behalf_of, identity=identity)

    def _attach(self, signed: dict, holder: dict, *, on_behalf_of: str | None, identity: str | None) -> dict:
        """Write the facet into ``holder`` (a member of ``signed``) and compute its value over ``signed`` without that value."""
        import base64

        facet: dict[str, object] = {
            "_producer": "urn:rask:lakehouse",
            "_schemaURL": _SIGNATURE_FACET_SCHEMAS[self.canon],
            "alg": "Ed25519",
            "canon": self.canon,
            "kid": self.kid,
            "identity": identity or self.identity,
        }
        if on_behalf_of is not None:
            facet["onBehalfOf"] = on_behalf_of
        holder["rask_signature"] = facet
        import rfc8785

        canonical = canon_1(signed) if self.canon == 1 else rfc8785.dumps(signed)
        facet["signature"] = base64.urlsafe_b64encode(self._key.sign(canonical)).decode().rstrip("=")
        return signed


@pytest.fixture
def event_signer() -> type[EventSigner]:
    """The signing-identity factory: `event_signer("service-catalog")` mints a fresh Ed25519 identity, signing under canon 2
    unless `canon=1` asks for the form an event still stored was signed under."""
    return EventSigner


#: The suite's OpenFGA: in memory, its check and iterator caches on for longer than any test (:class:`OpenFgaServer`).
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
    """The pinned OpenFGA on loopback, in memory, so a test asserts who may do what rather than which relation was asked ([[LH-235]]).

    The binary is the one `.dagger/governed.go`'s `openfgaImage` carries: `dagger call test` copies it onto PATH, and
    `make openfga` exports it to `.localbin/openfga` from the same image. Missing, the fixture fails rather than skips, so
    a lane without it reports the gap. Two free ports are picked here and handed to the server, and a port another xdist
    worker took in between makes the server exit, which is retried on new ports.

    It runs with OpenFGA's check and iterator caches on, for longer than any test, as a platform's OpenFGA may run them
    for scale ([[LH-488]]): a read that does not ask for `HIGHER_CONSISTENCY` is then answered from a cache a revoke
    left stale, so a test that revokes and reads again proves the read asked for a fresh answer.
    """

    def __init__(self, binary: str, log_dir: pathlib.Path, *, flags: tuple[str, ...] = (), settings: Mapping[str, str] | None = None) -> None:
        """Start ``binary`` with ``flags`` (the in-memory datastore and the long caches above when none are given) and the
        ``OPENFGA_*`` environment ``settings``, which a flag overrides."""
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
            # A file, not a pipe: nothing reads a running server's stderr, and a full pipe would block it mid-session.
            log = log_dir / f"openfga-{attempt}.log"
            # The server holds its own copy of the log's descriptor; the fixture's copy closes once it has started.
            with log.open("wb") as stderr:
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
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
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
    """One OpenFGA per worker; every test takes its own store on it (`openfga_store`), so session scope holds."""
    server = OpenFgaServer(_openfga_binary(), tmp_path_factory.mktemp("openfga"))
    yield server
    server.close()


@pytest.fixture
def openfga_on_postgres(tmp_path: pathlib.Path) -> Iterator[Callable[[str, Mapping[str, str]], OpenFgaStore]]:
    """Start the pinned OpenFGA on the Postgres database a URL names, migrated as the release's migrate Job migrates it,
    with the ``OPENFGA_*`` settings given, and answer a fresh store on it; every server started is stopped at teardown.

    For a claim about how OpenFGA answers under a deployment's own settings: its datastore pool and resolver are
    Postgres-bound, so the in-memory `openfga` cannot show them.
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
    """A fresh store on `openfga` holding the model the services load, provisioned as the catalog provisions its own."""

    def __init__(self, url: str) -> None:
        import asyncio
        import uuid
        from contextlib import nullcontext

        self.url = url
        # The bootstrap seam on a throwaway store, so the model a test is judged by is the one the catalog writes. The
        # store is the test's own and this process its only creator, so the creation needs no order.
        threads = ThreadSet("own")
        try:
            provisioned = fga_provision.provision(  # noqa: TID251
                url, token_file=None, threads=threads, store_work=nullcontext, store_name=f"test-{uuid.uuid4().hex}"
            )
            self.store_id, self.model_id = asyncio.run(provisioned)
        finally:
            threads.close()

    def write(self, *tuples: tuple[str, str, str]) -> None:
        """Write `(user, relation, object)` tuples straight to the store, as a write past every door would."""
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
        """Delete `(user, relation, object)` tuples straight from the store: the drift a test starts from, which no door produces."""
        import asyncio

        from openfga_sdk.client.models import ClientTuple, ClientWriteRequest

        async def _delete() -> None:
            async with fga_provision.make_client(self.url, self.store_id, self.model_id, token_file=None) as client:
                await client.write(ClientWriteRequest(deletes=[ClientTuple(user=u, relation=r, object=o) for u, r, o in tuples]))

        asyncio.run(_delete())

    def tuples(self) -> set[tuple[str, str, str]]:
        """Every `(user, relation, object)` the store holds, read back as an auditor reads it."""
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
    """A store of this test's own, so no test reads another's tuples."""
    return OpenFgaStore(openfga.url)
