"""OIDC token verification: PyJWT checks the token, and this module fetches and holds each issuer's signing keys.

A `kid` is the caller's unverified text, and a stalled issuer holds a worker thread for the whole of a fetch, so what a
request may fetch is limited. Keep these rules:

- A held `_Provider` is immutable and holds no HTTP client, so reading it fetches nothing.
- A fetch replaces what is held only when it brought a signing key; a failed one leaves the last good keys verifying.
- A request fetches only while nothing is held, or for a `kid` the held keys lack, and then at most once per
  `UNKNOWN_KID_REFRESH_INTERVAL_SECONDS` per issuer. Every other fetch is `OIDCVerifier.refresh`, in the background.

After an issuer rotates its keys, a token signed with a new one is admitted at the next such fetch.
"""

import asyncio
import itertools
import logging
import ssl
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import StrEnum
from typing import Annotated, Any, Final
from urllib.parse import urlsplit

import httpx
import jwt
from lance_namespace import ServiceUnavailableError, UnauthenticatedError
from opentelemetry import metrics
from pydantic import AfterValidator, BaseModel, ConfigDict, InstanceOf, SkipValidation, ValidationError

from lakehouse.governed.projected_token import read_token_file
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.paced_refetch import PacedRefetch, Turn
from lakehouse.process.turns import loop_turn, turn_failed


_DISCOVERY_SUFFIX = "/.well-known/openid-configuration"

#: The longest one discovery or key-set fetch takes, from its connect to the last byte of its body. One on a request path
#: holds that request's worker for as long. httpx's own timeout is per network wait, so an issuer that sends a byte every few
#: seconds never meets it. Resolving the issuer's name is not covered: the pod's resolver bounds it.
HTTP_FETCH_TIMEOUT_SECONDS = 15.0

#: The most bytes of a provider's document this process reads. A discovery document and a key set are a few kilobytes each.
MAX_DOCUMENT_BYTES: Final = 1024 * 1024

#: The least time between two fetches requests force at one issuer, so a flood of made-up `kid`s costs one fetch each
#: interval.
UNKNOWN_KID_REFRESH_INTERVAL_SECONDS: Final = 30.0

#: The longest a request waits for a fetch another request began, before it is answered 503.
REFRESH_FLIGHT_WAIT_SECONDS: Final = 1.0

#: The signing algorithms accepted, whatever a provider advertises. Never add `none` or an `HS*`: with a public key as the
#: verification key, anyone could then sign a token.
DEFAULT_ALLOWED_ALGORITHMS: tuple[str, ...] = (
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
)


class IDToken(BaseModel):
    """A verified token's claims; provider-specific ones are kept in `model_extra`."""

    model_config = ConfigDict(extra="allow")

    iss: str
    sub: str
    aud: str | list[str]
    exp: int
    iat: int


def _fetchable_url(url: str) -> str:
    """`url` as given; `ValueError` when it does not parse or is not HTTP."""
    if urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("must be an http or https URL")
    return url


class _Discovery(BaseModel):
    """The part of the provider's discovery document that is used."""

    issuer: str
    # Judged here so that a bad URL reads as a malformed document; later it would raise an error nothing maps.
    jwks_uri: Annotated[str, AfterValidator(_fetchable_url)]
    id_token_signing_alg_values_supported: list[str] = []


class _Provider(BaseModel):
    """A provider as one fetch found it."""

    # `arbitrary_types_allowed` for `keys`: a PyJWK is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    spec: InstanceOf[_Discovery]
    #: Where the key set was fetched from, which is in-cluster when discovery is overridden.
    jwks_uri: str
    algorithms: list[str]
    keys: SkipValidation[tuple[jwt.PyJWK, ...]]
    #: Where the fetch began in the verifier's order of fetches.
    began: int


log = logging.getLogger(__name__)

_failed_fetches = metrics.get_meter("lance.oidc").create_counter(
    "oidc.fetch.failed",
    unit="{fetch}",
    description="Fetches of an issuer's discovery document and signing keys, or of its keys alone, that brought no key to use, by configured"
    " issuer, whether the background refresh or a request made them. The keys held before go on verifying tokens.",
)


@contextmanager
def _counting_a_failure(configured_issuer: str) -> Generator[None]:
    """Count the fetch the block makes as failed when it raises."""
    try:
        yield
    except Exception:
        _failed_fetches.add(1, {"issuer": configured_issuer})
        raise


def claimed_issuer(token: str) -> str | None:
    """The issuer `token` claims, unverified and without a trailing slash; `None` for a token that names none.

    Use it only to pick a verifier.

    Raises:
        jwt.PyJWTError: The token does not decode.
    """
    claimed: object = jwt.decode(token, options={"verify_signature": False}).get("iss")
    return claimed.rstrip("/") if isinstance(claimed, str) else None


class _FetchCredential:
    """The bearer and the CA an issuer's fetches carry, for one that demands them, as a Kubernetes issuer may.

    The token file is read on every fetch, because the kubelet rotates it.
    """

    def __init__(self, token_file: str | None, ca_file: str | None) -> None:
        self._token_file = token_file
        self.ssl_context: ssl.SSLContext | None = ssl.create_default_context(cafile=ca_file) if ca_file else None

    def headers(self) -> dict[str, str]:
        if self._token_file is None:
            return {}
        return {"Authorization": f"Bearer {read_token_file(self._token_file)}"}

    def verify(self) -> ssl.SSLContext | bool:
        return self.ssl_context if self.ssl_context is not None else True


class _KeySet(BaseModel):
    """A JWK Set (RFC 7517 § 5), each key as the provider wrote it."""

    model_config = ConfigDict(frozen=True)

    keys: list[dict[str, Any]]


def _signing_keys(body: bytes) -> tuple[jwt.PyJWK, ...]:
    """The keys of the set `body` that sign (`use` of `sig` or none) and carry a `kid`, the ones PyJWT's client selects.

    Raises:
        ValidationError: `body` is not a JWK Set.
        jwt.PyJWKSetError: No key of the set can be built, or none of them signs.
    """
    built = jwt.PyJWKSet(_KeySet.model_validate_json(body).keys).keys
    signing = tuple(key for key in built if key.public_key_use in {"sig", None} and key.key_id)
    if not signing:
        raise jwt.PyJWKSetError("The JWK Set holds no signing key")
    return signing


def _fetch_failure(exc: BaseException) -> str:
    """What the requests that joined a fetch are told when it raised `exc`.

    An error other than `ProviderUnavailableError` is a defect here: the request that fetched answers 500, and those that
    joined it 503.
    """
    return str(exc) if isinstance(exc, ProviderUnavailableError) else "The OIDC issuer's fetch failed"


def _unavailable(turn: Turn[_Provider]) -> str | None:
    """Why the fetch a request joined brought nothing, or `None` when it landed or none was joined."""
    if turn.waited_out:
        return f"The OIDC issuer did not answer within {REFRESH_FLIGHT_WAIT_SECONDS} s"
    return turn.failed


class TokenFault(StrEnum):
    """Why a presented token proves nobody: the closed set an audit record names it from, holding none of the token's text."""

    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    WRONG_AUDIENCE = "wrong_audience"
    UNKNOWN_ISSUER = "unknown_issuer"
    #: It names no key its issuer publishes.
    UNKNOWN_KEY = "unknown_key"
    #: The key it names did not sign it, or not with that key's algorithm.
    BAD_SIGNATURE = "bad_signature"
    #: Any other: it does not decode, or its claims name no principal this door takes.
    MALFORMED = "malformed"


#: What PyJWT raises for each fault a verified read finds; any other of its errors is `TokenFault.MALFORMED`.
_FAULT_OF: Final[frozendict[type[Exception], TokenFault]] = frozendict(
    {
        jwt.ExpiredSignatureError: TokenFault.EXPIRED,
        jwt.ImmatureSignatureError: TokenFault.NOT_YET_VALID,
        jwt.InvalidAudienceError: TokenFault.WRONG_AUDIENCE,
        jwt.InvalidIssuerError: TokenFault.UNKNOWN_ISSUER,
        jwt.InvalidSignatureError: TokenFault.BAD_SIGNATURE,
        jwt.InvalidAlgorithmError: TokenFault.BAD_SIGNATURE,
    }
)


class RefusedTokenError(UnauthenticatedError):
    """The presented token proves nobody, for ``fault``.

    The door records the fault and raises the plain spec class with this message, so the caller is told no more than that.
    """

    def __init__(self, message: str = "Invalid or expired token", *, fault: TokenFault = TokenFault.MALFORMED) -> None:
        super().__init__(message)
        self.fault = fault


class ProviderUnavailableError(ServiceUnavailableError):
    """The provider's documents, or this deployment's configuration of it, could not be used (503); never the token's fault.

    The message names the URL or setting that failed. It reaches the log only, since a door redacts a 503's detail.
    """


def _require_https(url: str, *, label: str, allow_insecure: bool) -> None:
    """Refuse a URL that is not HTTPS, unless `allow_insecure` (for a development provider)."""
    if allow_insecure:
        return
    try:
        scheme = urlsplit(url).scheme
    except ValueError as exc:
        log.warning("oidc_url_unparseable", extra={"label": label, "error": str(exc)})
        raise ProviderUnavailableError(f"OIDC {label} is not a URL") from exc
    if scheme != "https":
        log.warning("oidc_insecure_url", extra={"label": label, "scheme": scheme})
        raise ProviderUnavailableError(f"OIDC {label} must use HTTPS (set RASK_OIDC_ALLOW_INSECURE=true for dev IdPs)")


class OIDCVerifier:
    """Verify tokens of one or more issuers, holding each issuer's discovery document and keys.

    One instance is shared by every request of the process. The constructor dials nobody.
    """

    def __init__(
        self,
        issuer: str | list[str],
        audience: str,
        cache_ttl: int,
        *,
        allowed_algorithms: tuple[str, ...] | list[str] = DEFAULT_ALLOWED_ALGORITHMS,
        leeway: int = 60,
        allow_insecure: bool = False,
        discovery_overrides: dict[str, str] | None = None,
        fetch_token_file: str | None = None,
        ca_file: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure the verifier.

        Args:
            issuer: The issuer or issuers whose tokens are accepted.
            audience: The audience a token must name.
            cache_ttl: Seconds between two background fetches of each issuer's keys.
            allowed_algorithms: The signing algorithms accepted, narrowed by what the provider advertises.
            leeway: Seconds of clock difference allowed when a token's times are checked.
            allow_insecure: Admit issuer and key-set URLs that are not HTTPS.
            discovery_overrides: For an issuer whose public URL the cluster cannot reach, the base URL its documents are
                fetched from. Tokens are still judged against the issuer itself.
            fetch_token_file: The projected token presented on each fetch.
            ca_file: The CA the fetches trust, in place of the default ones.
            clock: The monotonic clock the pace of the requests' fetches is kept by.
        """
        issuers = [issuer] if isinstance(issuer, str) else list(issuer)
        if not issuers:
            raise ValueError("OIDCVerifier requires at least one issuer")
        self._issuers = list(dict.fromkeys(iss.rstrip("/") for iss in issuers))
        self._discovery_overrides = {iss.rstrip("/"): url.rstrip("/") for iss, url in (discovery_overrides or {}).items()}
        self._audience = audience
        self._ttl = cache_ttl
        self._clock = clock
        # Two per issuer, so a first fetch of the provider and a refetch for an unknown `kid` do not delay each other.
        self._refresh_paces = {iss: self._pace(clock) for iss in self._issuers}
        self._discovery_paces = {iss: self._pace(clock) for iss in self._issuers}
        self._leeway = leeway
        self._allow_insecure = allow_insecure
        self._credential = _FetchCredential(fetch_token_file, ca_file)
        self._allowed = list(dict.fromkeys(alg.upper() for alg in allowed_algorithms))
        if not self._allowed:
            raise ValueError("OIDCVerifier requires a non-empty algorithm allowlist")
        # The provider held for each configured issuer; written only by `_install`.
        self._held: dict[str, _Provider] = {}
        # A count orders the fetches, since two may begin within one tick of the clock.
        self._fetches_begun = itertools.count()
        self._install_lock = threading.Lock()
        for iss in self._issuers:
            # Without a 0 to rise from, an alert on the counter's increase would miss an issuer's first failure.
            _failed_fetches.add(0, {"issuer": iss})

    @staticmethod
    def _pace(clock: Callable[[], float]) -> PacedRefetch[_Provider]:
        return PacedRefetch[_Provider](interval_seconds=UNKNOWN_KID_REFRESH_INTERVAL_SECONDS, clock=clock, failure_of=_fetch_failure)

    def _safe_algorithms(self, advertised: list[str]) -> list[str]:
        """The allowed algorithms the provider advertises, in the allowlist's order; empty when they share none.

        A provider that advertises nothing gets the whole allowlist, since the field is optional (RFC 8414).
        """
        advertised_upper = {alg.upper() for alg in advertised}
        if not advertised_upper:
            return list(self._allowed)
        return [alg for alg in self._allowed if alg in advertised_upper]

    def _resolve(self, configured_issuer: str) -> _Provider:
        """The provider held for `configured_issuer`, whatever its age, or one fetched now when none is held.

        Raises:
            ProviderUnavailableError: None is held, and the fetch made or joined failed or outlasted the wait, or the pace
                allows no fetch yet.
        """
        held = self._held.get(configured_issuer)
        if held is not None:
            return held
        with self._discovery_paces[configured_issuer].turn(join_seconds=REFRESH_FLIGHT_WAIT_SECONDS) as turn:
            if turn.fetches and turn.flight is not None:
                with _counting_a_failure(configured_issuer):
                    turn.flight.landed = self._install(configured_issuer, self._fetch(configured_issuer))
        if (unavailable := _unavailable(turn)) is not None:
            raise ProviderUnavailableError(unavailable)
        landed = turn.flight.landed if turn.flight is not None else None
        # A request allowed no fetch reads again: one that ended since the first read may have landed.
        held = landed if landed is not None else self._held.get(configured_issuer)
        if held is None:
            raise ProviderUnavailableError(f"The OIDC issuer {configured_issuer} has not answered yet")
        return held

    def _fetch(self, configured_issuer: str) -> _Provider:
        """Fetch the issuer's discovery document and then its key set; blocking.

        No token is read here, so every failure is the provider's or the configuration's.

        Raises:
            ProviderUnavailableError: A fetch failed, or what arrived cannot be used.
        """
        began = self._begin_fetch()
        override = self._discovery_overrides.get(configured_issuer)
        discovery_base = configured_issuer if override is None else override
        _require_https(
            discovery_base + _DISCOVERY_SUFFIX,
            label="issuer" if override is None else "discovery override",
            allow_insecure=self._allow_insecure,
        )
        try:
            # Parsed by the model, so that a body that is no JSON raises a `ValidationError` too.
            spec = _Discovery.model_validate_json(self._get(f"{discovery_base}{_DISCOVERY_SUFFIX}"))
        except (httpx.HTTPError, OSError, UnicodeError) as exc:
            log.warning("oidc_discovery_unreachable", extra={"discovery_base": discovery_base, "error": str(exc)})
            raise ProviderUnavailableError(f"The OIDC issuer could not be reached at {discovery_base}{_DISCOVERY_SUFFIX}") from exc
        except ValidationError as exc:
            log.warning("oidc_discovery_malformed", extra={"discovery_base": discovery_base, "error": str(exc)})
            raise ProviderUnavailableError(f"The OIDC discovery document at {discovery_base}{_DISCOVERY_SUFFIX} is not a discovery document") from exc

        # A document that names another issuer may be forged, and its keys would then verify forged tokens.
        if spec.issuer.rstrip("/") != configured_issuer:
            log.warning("oidc_discovery_issuer_mismatch", extra={"configured": configured_issuer, "advertised": spec.issuer})
            raise ProviderUnavailableError("The OIDC discovery document advertises a different issuer than this deployment is configured for")

        # Keys under the public issuer are fetched from the override too; keys hosted elsewhere, from where they are.
        jwks_uri = spec.jwks_uri
        if override is not None and (jwks_uri == configured_issuer or jwks_uri.startswith(configured_issuer + "/")):
            jwks_uri = override + jwks_uri[len(configured_issuer) :]
        _require_https(jwks_uri, label="jwks_uri", allow_insecure=self._allow_insecure)
        algorithms = self._safe_algorithms(spec.id_token_signing_alg_values_supported)
        if not algorithms:
            log.warning("oidc_no_common_algorithm", extra={"advertised": spec.id_token_signing_alg_values_supported, "allowed": self._allowed})
            raise ProviderUnavailableError("No mutually-supported OIDC signing algorithm")

        return _Provider(spec=spec, jwks_uri=jwks_uri, algorithms=algorithms, keys=self._fetch_keys(jwks_uri), began=began)

    def _get(self, url: str) -> bytes:
        """``url``'s body, fetched now into a fresh client, whole within `HTTP_FETCH_TIMEOUT_SECONDS`. Blocking.

        On an event loop of its own, because only a cancellation ends a wait that keeps receiving a byte at a time.

        Raises:
            httpx.HTTPError: The request failed, its answer was not 200, or its body is over `MAX_DOCUMENT_BYTES`.
            OSError: The fetch credential did not read, or the time ran out (`TimeoutError`).
            UnicodeError: The fetch credential's file holds bytes that are no text, or text no header can carry.
        """

        async def fetched() -> bytes:
            body = bytearray()
            async with (
                asyncio.timeout(HTTP_FETCH_TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=HTTP_FETCH_TIMEOUT_SECONDS, verify=self._credential.verify()) as client,
                client.stream("GET", url, headers=self._credential.headers()) as response,
            ):
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_DOCUMENT_BYTES:
                        raise httpx.ReadError(f"the document is over {MAX_DOCUMENT_BYTES} bytes")
            return bytes(body)

        return asyncio.run(fetched())

    def _begin_fetch(self) -> int:
        """Where a fetch beginning now stands in this verifier's order of fetches."""
        with self._install_lock:
            return next(self._fetches_begun)

    def _install(self, configured_issuer: str, fetched: _Provider) -> _Provider:
        """Hold `fetched` unless what is held began later, and return what is held then.

        The order is by beginning, so a fetch begun before a key rotation and landing after it cannot bring old keys back.
        """
        with self._install_lock:
            held = self._held.get(configured_issuer)
            if not fetched.keys or (held is not None and held.began > fetched.began):
                if held is None:
                    raise ProviderUnavailableError(f"The OIDC key set at {fetched.jwks_uri} holds no usable signing key")
                return held
            self._held[configured_issuer] = fetched
            return fetched

    def _fetch_keys(self, jwks_uri: str) -> tuple[jwt.PyJWK, ...]:
        """The signing keys of the set at `jwks_uri`, fetched now, once.

        Redirects are not followed, so the fetch credential reaches no host but the one named.

        Raises:
            ProviderUnavailableError: The set could not be fetched, or holds no usable signing key.
        """
        try:
            body = self._get(jwks_uri)
        except (httpx.HTTPError, OSError, UnicodeError) as exc:
            log.warning("oidc_jwks_unreachable", extra={"jwks_uri": jwks_uri, "error": str(exc)})
            raise ProviderUnavailableError(f"The OIDC key set could not be reached at {jwks_uri}") from exc
        try:
            return _signing_keys(body)
        # Everything read here is the provider's, and building a key raises errors with no common type: `TypeError`, and
        # `cryptography`'s own. One missed would answer 500 and be audited as the caller's bad token.
        except Exception as exc:
            log.warning("oidc_jwks_malformed", extra={"jwks_uri": jwks_uri, "error": str(exc)})
            raise ProviderUnavailableError(f"The OIDC key set at {jwks_uri} holds no usable signing key") from exc

    def refresh(self) -> list[tuple[str, str]]:
        """Fetch every issuer's document and keys now, and return an `(issuer, reason)` for each that failed.

        It never raises, so an unreachable issuer does not stop a pod. A failed fetch leaves the keys held before it.
        """
        failures: list[tuple[str, str]] = []
        for configured in self._issuers:
            try:
                with _counting_a_failure(configured):
                    self._install(configured, self._fetch(configured))
            except ProviderUnavailableError as exc:
                turn_failed(type(exc))
                failures.append((configured, str(exc)))
            except Exception as exc:  # a defect, which the background loop must outlive
                log.exception("oidc_refresh_unexpected_failure", extra={"issuer": configured})
                turn_failed(type(exc))
                failures.append((configured, f"{type(exc).__name__}: {exc}"))
        return failures

    async def refresh_forever(self, threads: ThreadSet) -> None:
        """Run `refresh` on `threads` every `cache_ttl` seconds until cancelled; a failed fetch is logged."""
        while True:
            await asyncio.sleep(self._ttl)
            with loop_turn():
                failures = await threads.run(self.refresh)
            for issuer, reason in failures:
                log.warning("oidc_refresh_failed_serving_held_keys", extra={"issuer": issuer, "reason": reason})

    def _provider_for(self, token: str) -> _Provider:
        """The provider of the issuer the token claims. A token of any other issuer is refused 401 without a fetch."""
        try:
            claimed = claimed_issuer(token)
        except jwt.PyJWTError as exc:
            raise RefusedTokenError from exc
        if claimed in self._issuers:
            return self._resolve(claimed)
        raise RefusedTokenError("Unrecognized token issuer", fault=TokenFault.UNKNOWN_ISSUER)

    def _signing_key_for(self, provider: _Provider, token: str) -> jwt.PyJWK:
        """The key the token's `kid` names, fetching the set again when the held one lacks it and the pace allows.

        Not `PyJWKClient.get_signing_key_from_jwt`, which raises one error for a set that could not be fetched (503) and
        for a `kid` the set lacks (401).

        Raises:
            RefusedTokenError: The token names no key, or one the set does not hold.
            ProviderUnavailableError: The fetch made or joined failed or outlasted the wait.
        """
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise RefusedTokenError from exc
        # No fetch could answer a token naming no key: every key held carries a `kid`.
        if not isinstance(kid, str):
            raise RefusedTokenError(fault=TokenFault.UNKNOWN_KEY)
        key = jwt.PyJWKClient.match_kid(list(provider.keys), kid)
        if key is not None:
            return key
        issuer = provider.spec.issuer.rstrip("/")
        with self._refresh_paces[issuer].turn(join_seconds=REFRESH_FLIGHT_WAIT_SECONDS) as turn:
            if turn.fetches and turn.flight is not None:
                base = self._held.get(issuer, provider)
                began = self._begin_fetch()
                with _counting_a_failure(issuer):
                    keys = self._fetch_keys(base.jwks_uri)
                    turn.flight.landed = self._install(
                        issuer, _Provider(spec=base.spec, jwks_uri=base.jwks_uri, algorithms=base.algorithms, keys=keys, began=began)
                    )
        if (unavailable := _unavailable(turn)) is not None:
            raise ProviderUnavailableError(unavailable)
        landed = turn.flight.landed if turn.flight is not None else None
        # Every request of one fetch is judged on what it installed, so a `refresh` meanwhile cannot split their answers.
        # A request allowed no fetch is judged on what is held now, which may be newer than `provider`.
        judged = landed if landed is not None else self._held.get(issuer, provider)
        key = jwt.PyJWKClient.match_kid(list(judged.keys), kid)
        if key is not None:
            return key
        raise RefusedTokenError(fault=TokenFault.UNKNOWN_KEY)

    def verify(self, token: str) -> IDToken:
        """Check a token's signature, issuer, audience and times, and return its claims.

        Raises:
            RefusedTokenError: The token is at fault. The message never says how.
            ProviderUnavailableError: The provider's documents or keys could not be used.
        """
        provider = self._provider_for(token)
        signing_key = self._signing_key_for(provider, token)
        try:
            payload = jwt.decode(
                token,
                # The `PyJWK`, not its `.key`: PyJWT then refuses a header naming another algorithm than the key's own
                # (RFC 8725 § 3.1). Given the raw key, it raises a `TypeError` that nothing here maps.
                signing_key,
                algorithms=provider.algorithms,
                audience=self._audience,
                issuer=provider.spec.issuer,
                leeway=self._leeway,
                options={
                    "require": ["exp", "iat", "aud", "sub"],
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
            # Inside the `try`: a signed token whose claims have the wrong types is a bad token, a 401.
            return IDToken.model_validate(payload)
        except (jwt.PyJWTError, ValidationError) as exc:
            raise RefusedTokenError(fault=_FAULT_OF.get(type(exc), TokenFault.MALFORMED)) from exc


__all__ = [
    "DEFAULT_ALLOWED_ALGORITHMS",
    "HTTP_FETCH_TIMEOUT_SECONDS",
    "REFRESH_FLIGHT_WAIT_SECONDS",
    "UNKNOWN_KID_REFRESH_INTERVAL_SECONDS",
    "IDToken",
    "OIDCVerifier",
    "ProviderUnavailableError",
    "RefusedTokenError",
    "TokenFault",
    "claimed_issuer",
]
