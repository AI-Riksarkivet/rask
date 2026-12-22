"""An IdP the estate cannot reach is OUR fault, and must be answered and audited as ours.

Proving the auth plane at startup, and surfacing the verdict on a condition rather than discovering it on the first
request, is a separate question; this one is the defect underneath it.

`door_caller.py` audits a MISSING verifier as `verifier_unavailable` and answers `ServiceUnavailableError` (503). A
verifier that exists but cannot reach its issuer is the same fact arriving later, so it gets the same reason and the
same status: charged to the token, every request of an outage would leave a record that its caller presented a bad
bearer when the bearer was never read.

THE ISSUER MISMATCH GOES WITH THEM, and that is the one worth arguing. It reads like a security
refusal ("defends against a tampered discovery doc") and it is — but it is a statement about the
DISCOVERY DOCUMENT versus this deployment's configuration, and the presented token plays no part in
it. Answering 401 tells a caller their credential is bad when it may be perfectly good, and the real
condition is that this service cannot currently trust its own issuer. `_provider_for`'s
"Unrecognized token issuer" stays a 401: that one IS about the token.
"""

import httpx
import pytest

from lakehouse.governed import oidc


ISSUER = "https://idp.example.test"


def _verifier(issuer: str | list[str] = ISSUER, *, allow_insecure: bool = False) -> oidc.OIDCVerifier:
    return oidc.OIDCVerifier(issuer=issuer, audience="rask", cache_ttl=300, allow_insecure=allow_insecure)


def _unverified_token() -> str:
    """A token whose ISSUER claim resolves, so `_provider_for` proceeds to discovery.

    Deliberately not a valid signed token: every case here must fail during discovery, BEFORE any
    signature is checked, which is exactly the window the defect lived in.
    """
    import jwt

    return jwt.encode(
        {"iss": ISSUER, "sub": "u1", "aud": "rask", "exp": 9999999999, "iat": 1}, "a-signing-key-the-unreachable-idp-never-checks", algorithm="HS256"
    )


def _discovery_document(monkeypatch: pytest.MonkeyPatch, **document: object) -> None:
    async def _serve(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": f"{ISSUER}/jwks", **document})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _serve)


def test_a_discovery_document_advertising_an_http_key_set_is_service_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key-set URL is the provider's to advertise, and the scheme check reads nothing else."""
    _discovery_document(monkeypatch, jwks_uri="http://idp.example.test/jwks")

    with pytest.raises(oidc.ProviderUnavailableError):
        _verifier().verify(_unverified_token())


@pytest.mark.parametrize(
    ("jwks_uri", "allow_insecure"),
    [
        pytest.param("https://[::1/jwks", False, id="https://[::1/jwks-https-only"),
        pytest.param("https://[::1/jwks", True, id="https://[::1/jwks-allow-insecure"),
        pytest.param("file:///etc/hostname", True, id="file:///etc/hostname-allow-insecure"),
    ],
)
def test_a_discovery_document_advertising_a_key_set_url_no_client_can_fetch_is_service_unavailable(
    monkeypatch: pytest.MonkeyPatch, jwks_uri: str, allow_insecure: bool
) -> None:
    """A URL that does not parse, or whose scheme is not HTTP, is the provider's whatever `allow_insecure` says."""
    _discovery_document(monkeypatch, jwks_uri=jwks_uri)

    with pytest.raises(oidc.ProviderUnavailableError):
        _verifier(allow_insecure=allow_insecure).verify(_unverified_token())
