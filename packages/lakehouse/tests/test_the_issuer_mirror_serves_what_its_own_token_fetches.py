"""The mirror serves the cluster issuer's discovery document and keys to OpenFGA, which sends no credential.

The cluster's issuer answers 401 without one and names a key address on another host, as k3s names its node's IP. The stub
issuer here does the same.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.governed.issuer_mirror import IssuerMirrorSettings, create_app
from lakehouse.process.lifecycle import mark_draining


#: The loggers the mirror's log setup moves, restored after the test that runs it.
_LOGGERS = ("", "catalog", "maintenance", "lakehouse")
_KEYS: dict[str, Any] = {"keys": [{"kty": "RSA", "kid": "k3s-1", "alg": "RS256", "use": "sig", "n": "AQAB", "e": "AQAB"}]}


class _Issuer(BaseModel):
    """A stub issuer on a free port: its URL, the token file it admits, every (path, bearer) it was sent, the answer it
    gives a path in place of its document, the seconds it waits before answering, and each path it answered after
    such a wait."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    url: str
    token: Path
    seen: list[tuple[str, str]] = Field(default_factory=list)
    answers: dict[str, tuple[int, bytes]] = Field(default_factory=dict)
    stall: list[float] = Field(default_factory=lambda: [0.0])
    stalled_answers: list[str] = Field(default_factory=list)


@pytest.fixture
def issuer(tmp_path: Path) -> Iterator[_Issuer]:
    token = tmp_path / "token"
    token.write_text("mirror-token-1\n")
    stub: list[_Issuer] = []

    class Issuer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            this = stub[0]
            bearer = self.headers.get("authorization", "")
            this.seen.append((self.path, bearer))
            if stalled := this.stall[0]:
                time.sleep(stalled)
                this.stalled_answers.append(self.path)
            if bearer != f"Bearer {token.read_text().strip()}":
                status, data = 401, json.dumps({"kind": "Status", "code": 401}).encode()
            elif self.path in this.answers:
                status, data = this.answers[self.path]
            elif self.path == "/.well-known/openid-configuration":
                discovery = {"issuer": "https://kubernetes.default.svc.cluster.local", "jwks_uri": f"{this.url}/node-ip/openid/v1/jwks"}
                status, data = 200, json.dumps(discovery).encode()
            elif self.path == "/node-ip/openid/v1/jwks":
                status, data = 200, json.dumps(_KEYS).encode()
            else:
                status, data = 404, b"{}"
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — the stdlib's own parameter name
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Issuer)
    stub.append(_Issuer(url=f"http://127.0.0.1:{server.server_port}", token=token))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield stub[0]
    finally:
        server.shutdown()
        server.server_close()


def test_a_verifier_with_no_credential_reads_the_discovery_and_keys_through_the_mirror(issuer: _Issuer) -> None:
    settings = IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(issuer.token))

    with TestClient(create_app(settings)) as verifier:
        discovery = verifier.get("/.well-known/openid-configuration")
        issuer.token.write_text("mirror-token-2\n")
        keys = verifier.get("/openid/v1/jwks")

    assert (discovery.status_code, keys.status_code) == (200, 200), f"{discovery.text} {keys.text}"
    assert discovery.json() == {"issuer": "https://kubernetes.default.svc.cluster.local", "jwks_uri": "http://rask-issuer-mirror:8080/openid/v1/jwks"}
    assert keys.json() == _KEYS
    keys_fetched_with = [bearer for path, bearer in issuer.seen if path == "/node-ip/openid/v1/jwks"]
    assert (issuer.seen[0][1], keys_fetched_with) == ("Bearer mirror-token-1", ["Bearer mirror-token-2"])


def test_the_mirror_is_ready_while_the_issuer_answers_it_and_never_once_it_drains(issuer: _Issuer, tmp_path: Path) -> None:
    """`/readyz` is what the kubelet asks. It names neither the issuer's address nor its answer."""
    app = create_app(IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(issuer.token)))
    refused = tmp_path / "refused"
    refused.write_text("a token the issuer does not admit\n")
    unanswered = create_app(IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(refused)))

    not_started = TestClient(app).get("/readyz")
    with TestClient(app) as probe, TestClient(unanswered) as cut_off:
        ready = probe.get("/readyz")
        out_of_rotation = cut_off.get("/readyz")
        mark_draining(app)
        draining = probe.get("/readyz")

    assert (not_started.status_code, not_started.json()["status"]) == (503, "starting")
    assert (ready.status_code, ready.json()) == (200, {"status": "ready", "components": {"issuer": "healthy"}})
    assert (out_of_rotation.status_code, out_of_rotation.json()) == (503, {"status": "unhealthy", "components": {"issuer": "unavailable"}})
    assert (draining.status_code, draining.json()["status"]) == (503, "shutting_down")


def test_a_probe_answers_while_the_issuer_is_slow_to(issuer: _Issuer) -> None:
    """The kubelet waits one second for a probe, so it is answered from what the mirror last learned of the issuer.

    The test compares the order of the answers and no times, because a loaded host can stall for longer than that second.
    """
    app = create_app(IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(issuer.token)))

    with TestClient(app) as probe:
        issuer.stall[0] = 2.0
        ready = probe.get("/readyz")
        answered_before_the_probe = list(issuer.stalled_answers)
        issuer.stall[0] = 0.0

    assert (ready.status_code, answered_before_the_probe) == (200, [])


@pytest.mark.parametrize(
    ("path", "answer", "door"),
    [
        pytest.param("/.well-known/openid-configuration", b"<html>a proxy's page</html>", "/.well-known/openid-configuration", id="discovery-not-json"),
        pytest.param("/.well-known/openid-configuration", b'{"issuer": "https://kubernetes.default.svc"}', "/openid/v1/jwks", id="discovery-without-jwks-uri"),
        pytest.param("/node-ip/openid/v1/jwks", b'{"kid": "k3s-1"}', "/openid/v1/jwks", id="keys-without-a-key-set"),
    ],
)
def test_an_issuer_answer_that_is_not_its_document_is_the_specs_outage(issuer: _Issuer, path: str, answer: bytes, door: str) -> None:
    """The issuer answers 200, and the body is a proxy's page or a document that names no key set."""
    settings = IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(issuer.token))
    issuer.answers[path] = (200, answer)

    with TestClient(create_app(settings)) as verifier:
        served = verifier.get(door)
        probed = verifier.get("/readyz")

    assert (served.status_code, served.json()["code"], served.json()["type"]) == (503, 17, "https://lance.org/problems/issuerunanswerederror"), served.text
    assert probed.status_code == (503 if path == "/.well-known/openid-configuration" else 200)


def test_an_issuer_that_refuses_the_mirror_is_the_specs_outage_and_its_address_stays_in_the_log(
    issuer: _Issuer, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Anybody may call the mirror, so it tells the issuer's address to the operator's log alone."""
    url = issuer.url
    refused = tmp_path / "refused"
    refused.write_text("a token the issuer does not admit\n")
    settings = IssuerMirrorSettings(issuer=url, public_url="http://rask-issuer-mirror:8080", token_file=str(refused))
    caplog.set_level(logging.WARNING)

    with TestClient(create_app(settings)) as verifier:
        answer = verifier.get("/.well-known/openid-configuration")

    assert (answer.status_code, answer.headers["content-type"]) == (503, "application/problem+json"), answer.text
    assert (answer.json()["code"], answer.json()["type"]) == (17, "https://lance.org/problems/issuerunanswerederror")
    assert url not in answer.text
    told = [
        (record.levelname, vars(record)["url"], vars(record)["status"])
        for record in caplog.records
        if record.getMessage() == "issuer_mirror_upstream_unanswered"
    ]
    assert set(told) == {("WARNING", f"{url}/.well-known/openid-configuration", 401)}


@pytest.fixture
def unconfigured_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No handler on the root logger until the app's own setup adds one, at the default level; restored after."""
    saved = {name: (list(logging.getLogger(name).handlers), logging.getLogger(name).level) for name in _LOGGERS}
    monkeypatch.delenv("RASK_LOG_LEVEL", raising=False)
    logging.getLogger().handlers = []
    yield
    for name, (handlers, level) in saved.items():
        logging.getLogger(name).handlers, logging.getLogger(name).level = handlers, level


def test_a_mirror_whose_own_token_cannot_be_read_says_so_and_names_no_file(
    issuer: _Issuer, tmp_path: Path, capsys: pytest.CaptureFixture[str], unconfigured_logging: None
) -> None:
    """Anybody may call the mirror, so the path of its token file goes to the log alone."""
    settings = IssuerMirrorSettings(issuer=issuer.url, public_url="http://rask-issuer-mirror:8080", token_file=str(tmp_path / "absent"))

    with TestClient(create_app(settings)) as verifier:
        answer = verifier.get("/.well-known/openid-configuration")

    own = [" ".join(line.split()[2:]) for line in capsys.readouterr().out.splitlines() if re.match(r"\S+ \S+ \S+ +lakehouse\.governed\.issuer_mirror ", line)]
    assert (answer.status_code, answer.json()["code"], issuer.seen) == (503, 17, [])
    assert str(tmp_path) not in answer.text
    assert {line for line in own if "issuer_mirror_token_unreadable" in line} == {"ERROR lakehouse.governed.issuer_mirror [-] — issuer_mirror_token_unreadable"}
