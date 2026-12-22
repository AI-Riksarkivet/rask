"""Ed25519 signatures over lineage and control events, so that nobody can forge the author an event names.

The signature is a facet inside the event, `rask_signature`: in `run.facets` or `dataset.facets` of an OpenLineage event,
and at the top level of a control event. It covers the whole event except its own value, so the signer, the key id, the
canonical form and the delegation cannot be rewritten on the way. The signer must be the author the event names, or a
delegator that declares whom it signs for. Keys are NATS NKEYs, and a verifier holds public ones only.
"""

import base64
import binascii
import copy
import hashlib
import re
import string
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Final, Literal, Protocol, cast

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from lakehouse.events.lineage_events import AUTHOR_FACET
from lakehouse.events.openlineage import PRODUCER


SIGNATURE_FACET = "rask_signature"

#: The schema the facet names, `spec/facets/rask/RaskSignatureRunFacet.json`. A verifier never reads it.
SIGNATURE_FACET_SCHEMA_URL = "urn:rask:facets:2.0.0:RaskSignatureRunFacet.json"

_SIGNATURE_ALG = "Ed25519"

#: The canonical form a signer writes. Another form takes a new number.
_SIGNING_CANON: Final = 2

#: How deep containers may nest in a value that is signed or checked. Without a bound a crafted event would end the walk
#: in a `RecursionError`.
MAX_NESTING = 64

#: An NKEY is a type prefix, 32 bytes and a little-endian CRC-16/XMODEM, in base32 without padding. A user seed begins
#: `SU` and a public user key `U`.
_SEED_PREFIX = bytes([0x95, 0x00])
_PUBLIC_PREFIX = bytes([0xA0])
_SEED_TEXT_LENGTH = 58
_PUBLIC_TEXT_LENGTH = 56
_NKEY_ALPHABET = re.compile(r"[A-Z2-7]+")

#: The 64 bytes of an Ed25519 signature in base64url without padding.
_SIGNATURE_TEXT = re.compile(r"[A-Za-z0-9_-]{86}")
_KID_TEXT = r"^[0-9a-f]{16}$"

#: What a control event's `actor` begins with when it is a person. Any other actor, or none, is a service acting for itself.
_PERSON_ACTOR_PREFIX = "user:"

#: Why a signature was not accepted. A closed set, so a counter may be labelled with it.
type RefusalReason = Literal[
    "unsigned",
    "malformed",
    "alg",
    "canon",
    "signer",
    "delegation",
    "author",
    "encoding",
    "kid",
    "uncanonical",
    "signature",
    "error",
]


class CanonError(ValueError):
    """The value has no canonical form, so it cannot be signed or checked."""


class SignatureError(Exception):
    """An event's signature cannot be accepted, for `reason`."""

    def __init__(self, message: str, reason: RefusalReason) -> None:
        super().__init__(message)
        self.reason: RefusalReason = reason


class UnsignedEventError(SignatureError):
    """The event carries no `rask_signature` facet."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "unsigned")


class SignatureRefusedError(SignatureError):
    """The event carries a signature that is malformed, not permitted, or does not verify."""


class KeySourceUnavailableError(RuntimeError):
    """The keys an identity publishes could not be read. Check the event again later: this says nothing about it."""


def canon_2(value: object) -> bytes:
    """The bytes a signature covers: `value` in RFC 8785 (JCS) form, which any language's JCS library rebuilds.

    Raises:
        CanonError: `value` holds an integer beyond 2^53-1, a non-finite number, a lone surrogate or a type JSON has not,
            or nests deeper than `MAX_NESTING`.
    """
    _within_nesting(value, 0)
    try:
        # rfc8785 types only JSON values and refuses any other itself.
        return rfc8785.dumps(cast("Any", value))
    except rfc8785.CanonicalizationError as exc:
        raise CanonError(f"no RFC 8785 form: {exc}") from exc
    except UnicodeEncodeError as exc:
        # rfc8785 lets this escape for a lone surrogate in a member's name.
        raise CanonError("a member name holds a lone surrogate, which has no UTF-16 form") from exc


def _within_nesting(value: object, depth: int) -> None:
    if not isinstance(value, dict | list):
        return
    if depth >= MAX_NESTING:
        raise CanonError(f"nesting deeper than {MAX_NESTING} has no canonical form")
    for item in value.values() if isinstance(value, dict) else value:
        _within_nesting(item, depth + 1)


#: The canonical forms a verifier accepts, by the number a facet's `canon` names.
_CANONS: Final[frozendict[int, Callable[[object], bytes]]] = frozendict({2: canon_2})


def _encode_nkey(prefix: bytes, raw: bytes) -> str:
    body = prefix + raw
    return base64.b32encode(body + binascii.crc_hqx(body, 0).to_bytes(2, "little")).decode("ascii").rstrip("=")


def _decode_nkey(text: str, *, prefix: bytes, text_length: int, what: str) -> bytes:
    """The 32 bytes inside an NKEY of one type. `what` names the type in an error, which never echoes `text`.

    Raises:
        TypeError: `text` is not a string.
        ValueError: `text` is not an NKEY of that type in its one canonical spelling.
    """
    if not isinstance(text, str):
        raise TypeError(f"{what} must be a string, not {type(text).__name__}")
    text = text.strip(string.whitespace)
    if len(text) != text_length or _NKEY_ALPHABET.fullmatch(text) is None:
        raise ValueError(f"not an {what}: wrong length or alphabet")
    try:
        # The last character has spare bits that the checksum does not cover, so `canonical` refuses a second spelling.
        decoded = base64.b32decode(text, padded=False, canonical=True)
    except binascii.Error as exc:
        raise ValueError(f"not an {what}: not the canonical spelling") from exc
    body, checksum = decoded[:-2], decoded[-2:]
    if binascii.crc_hqx(body, 0) != int.from_bytes(checksum, "little"):
        raise ValueError(f"not an {what}: checksum mismatch")
    if not body.startswith(prefix):
        raise ValueError(f"not an {what}: wrong key type")
    return body[len(prefix) :]


def _kid_of(raw_public: bytes) -> str:
    return hashlib.sha256(raw_public).hexdigest()[:16]


def parse_published_keys(field: str) -> list[str]:
    """The public NKEYs in the comma-separated `keys` field an identity publishes, the current one first.

    An entry that is no key is kept here and skipped when keys are matched.
    """
    return [entry for entry in (part.strip(string.whitespace) for part in field.split(",")) if entry]


class SigningKey(BaseModel):
    """An identity's Ed25519 signing key.

    Safe to log: `repr` and `model_dump` show only the public key and `kid`, the first 16 hex characters of the public
    key's sha256.
    """

    model_config = ConfigDict(frozen=True)

    public_nkey: str
    kid: str
    _private: Ed25519PrivateKey = PrivateAttr()

    @classmethod
    def from_seed(cls, seed: str) -> SigningKey:
        """Load the key an NKEY user seed (`SU...`) encodes.

        Raises:
            TypeError: `seed` is not a string.
            ValueError: `seed` is not a well-formed NKEY user seed. The message never echoes it.
        """
        private = Ed25519PrivateKey.from_private_bytes(_decode_nkey(seed, prefix=_SEED_PREFIX, text_length=_SEED_TEXT_LENGTH, what="NKEY user seed"))
        raw_public = private.public_key().public_bytes_raw()
        key = cls(public_nkey=_encode_nkey(_PUBLIC_PREFIX, raw_public), kid=_kid_of(raw_public))
        key._private = private
        return key

    def sign(self, message: bytes) -> bytes:
        """The 64-byte Ed25519 signature of `message`."""
        return self._private.sign(message)


class Signature(BaseModel):
    """The `rask_signature` facet an event carries, a claim until it is verified.

    A member of the wrong type is an error. Members not named here are ignored, though the signature covers them.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="ignore")

    identity: str
    kid: str = Field(pattern=_KID_TEXT)
    value: str = Field(validation_alias="signature")
    alg: str
    canon: int
    on_behalf_of: str | None = Field(default=None, validation_alias="onBehalfOf")


class VerifiedSignature(BaseModel):
    """What a verification established. Read the signer here and never from the event."""

    model_config = ConfigDict(frozen=True)

    identity: str
    kid: str
    on_behalf_of: str | None = None


class PublicKeySource(Protocol):
    """Where a verifier reads the public NKEYs an identity publishes, the current one first.

    Both methods raise `KeySourceUnavailableError` when the list cannot be read or does not exist.
    """

    def published(self, identity: str) -> Sequence[str]:
        """The keys, which may come from a cache."""
        ...

    def refresh(self, identity: str) -> Sequence[str]:
        """The keys read again, asked for once when `published` did not list the signature's key.

        Raises `KeySourceUnavailableError` also when it declines the read to limit the rate.
        """
        ...


def _holder_key(event: Mapping[str, Any]) -> str | None:
    """The member that holds the event's facets, `run` or `dataset`. An event with both is a run's."""
    for holder in ("run", "dataset"):
        if isinstance(event.get(holder), dict):
            return holder
    return None


def _located_bag(event: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The member that holds the event's facets, and the facets."""
    holder = _holder_key(event)
    if holder is None:
        return None
    facets = event[holder].get("facets")
    return (holder, facets) if isinstance(facets, dict) else None


def author_of(event: Mapping[str, Any]) -> str | None:
    """The subject an OpenLineage event says it was authored by, a claim until its signature is verified."""
    located = _located_bag(event)
    facet = located[1].get(AUTHOR_FACET) if located else None
    sub = facet.get("sub") if isinstance(facet, dict) else None
    return sub if isinstance(sub, str) and sub else None


def _parse_signature(facet: object) -> Signature:
    """The facet, or a refusal that names the wrong members and never their values, which the sender chose."""
    try:
        return Signature.model_validate(facet)
    except ValidationError as exc:
        wrong = sorted({".".join(str(part) for part in problem["loc"]) or "facet" for problem in exc.errors()})
        raise SignatureRefusedError(f"the signature facet is malformed at: {', '.join(wrong)}", "malformed") from None


def _read_signature(event: Mapping[str, Any]) -> tuple[Signature, str]:
    """An OpenLineage event's signature, and the member that holds its facets."""
    located = _located_bag(event)
    if located is None or SIGNATURE_FACET not in located[1]:
        raise UnsignedEventError("the event carries no signature")
    holder, bag = located
    return _parse_signature(bag[SIGNATURE_FACET]), holder


def _read_control_signature(envelope: Mapping[str, Any]) -> Signature:
    if SIGNATURE_FACET not in envelope:
        raise UnsignedEventError("the event carries no signature")
    return _parse_signature(envelope[SIGNATURE_FACET])


def signature_of(event: Mapping[str, Any]) -> Signature | None:
    """The signature an OpenLineage event claims, not verified; `None` when it is absent or malformed."""
    try:
        return _read_signature(event)[0]
    except SignatureError:
        return None


def control_signature_of(envelope: Mapping[str, Any]) -> Signature | None:
    """The signature a control event claims, not verified; `None` when it is absent or malformed."""
    try:
        return _read_control_signature(envelope)
    except SignatureError:
        return None


def _person_actor(envelope: Mapping[str, Any]) -> str | None:
    """A control event's `actor` when it is a person, or `None` for a service."""
    actor = envelope.get("actor")
    return actor if isinstance(actor, str) and actor.startswith(_PERSON_ACTOR_PREFIX) else None


def _facet_without_value(facet: Mapping[str, Any]) -> dict[str, Any]:
    return {member: value for member, value in facet.items() if member != "signature"}


def _without_signature_value(event: Mapping[str, Any], holder: str) -> dict[str, Any]:
    """The event as it was signed: everything except the signature's value. Shares its parts with `event`."""
    section = event[holder]
    facets = section["facets"]
    return {**event, holder: {**section, "facets": {**facets, SIGNATURE_FACET: _facet_without_value(facets[SIGNATURE_FACET])}}}


def _control_without_signature_value(envelope: Mapping[str, Any]) -> dict[str, Any]:
    """A control event as it was signed: everything except the signature's value."""
    return {**envelope, SIGNATURE_FACET: _facet_without_value(envelope[SIGNATURE_FACET])}


def _signature_facet(key: SigningKey, identity: str, on_behalf_of: str | None) -> dict[str, Any]:
    """The facet before its value is computed.

    Raises:
        TypeError: `key` is not a `SigningKey`.
        ValueError: `identity` or `on_behalf_of` is empty.
    """
    if not isinstance(key, SigningKey):
        raise TypeError(f"a signature is made with a SigningKey, not {type(key).__name__}")
    if not identity:
        raise ValueError("a signature must name the identity that made it, or a verifier cannot choose a key")
    if on_behalf_of is not None and not on_behalf_of:
        raise ValueError("an empty on_behalf_of is a caller error: pass the subject being acted for, or omit it entirely")
    facet: dict[str, Any] = {
        "_producer": PRODUCER,
        "_schemaURL": SIGNATURE_FACET_SCHEMA_URL,
        "alg": _SIGNATURE_ALG,
        "canon": _SIGNING_CANON,
        "kid": key.kid,
        "identity": identity,
    }
    if on_behalf_of is not None:
        facet["onBehalfOf"] = on_behalf_of
    return facet


def _signed_copy(signed: dict[str, Any], facet: dict[str, Any], key: SigningKey) -> dict[str, Any]:
    """A copy of `signed` with its signature. `facet` must be the very object inside `signed`, still without a value."""
    # The right side runs first, so the bytes signed do not hold the value.
    facet["signature"] = base64.urlsafe_b64encode(key.sign(_CANONS[_SIGNING_CANON](signed))).decode("ascii").rstrip("=")
    return copy.deepcopy(signed)


def attach_signature(payload: Mapping[str, Any], *, key: SigningKey, identity: str, on_behalf_of: str | None = None) -> dict[str, Any]:
    """A signed copy of an OpenLineage event.

    Signing an event that is already signed replaces its signature, and the same event and key give the same signature.

    Args:
        payload: The event as the JSON the bus will carry.
        key: The signer's key.
        identity: The signer, whose published keys a verifier reads.
        on_behalf_of: The author the event names, when the signer acts for somebody else. Leave it out when the signer is
            the author.

    Raises:
        TypeError: `key` is not a `SigningKey`.
        ValueError: `identity` or `on_behalf_of` is empty, or the event has no run or dataset to hold the facet.
        CanonError: The event has no canonical form.
    """
    facet = _signature_facet(key, identity, on_behalf_of)
    holder = _holder_key(payload)
    if holder is None:
        raise ValueError("this event carries no run or dataset, so a signature has nowhere to ride")
    section = payload[holder]
    signed = {**payload, holder: {**section, "facets": {**(section.get("facets") or {}), SIGNATURE_FACET: facet}}}
    return _signed_copy(signed, facet, key)


def attach_control_signature(envelope: Mapping[str, Any], *, key: SigningKey, identity: str, on_behalf_of: str | None = None) -> dict[str, Any]:
    """A signed copy of a control event.

    Args:
        envelope: The event as the JSON the bus will carry, with its times already text.
        key: The signer's key.
        identity: The signer, whose published keys a verifier reads.
        on_behalf_of: The event's whole `actor` when that is a person (`user:...`). Leave it out for a service.

    Raises:
        TypeError: `key` is not a `SigningKey`.
        ValueError: `identity` or `on_behalf_of` is empty, or the actor is a person and `on_behalf_of` is missing. Every
            door would refuse such an event, and it would be lost.
        CanonError: The event has no canonical form.
    """
    facet = _signature_facet(key, identity, on_behalf_of)
    if on_behalf_of is None and _person_actor(envelope) is not None:
        raise ValueError("a control event for a person verifies only under a declared delegation: sign it as a delegator with on_behalf_of set to its actor")
    return _signed_copy({**envelope, SIGNATURE_FACET: facet}, facet, key)


def _refused(reason: RefusalReason, message: str) -> SignatureRefusedError:
    return SignatureRefusedError(message, reason)


def _check_claimed_signer(claim: Signature, *, signers: frozenset[str]) -> None:
    """Refuse another algorithm, an unknown canonical form, or an identity that may not sign."""
    if claim.alg != _SIGNATURE_ALG:
        raise _refused("alg", f"the signature names algorithm {claim.alg!r}, not {_SIGNATURE_ALG}")
    if claim.canon not in _CANONS:
        raise _refused("canon", f"the signature names canonicalization {claim.canon}, not one of {sorted(_CANONS)}")
    if claim.identity not in signers:
        raise _refused("signer", f"{claim.identity!r} is not an identity that may sign")


def _check_authorship(claim: Signature, author: str | None, *, signs_unaided: bool, delegators: frozenset[str]) -> None:
    """Refuse a signer that may not vouch for `author`. `signs_unaided` says it may without a delegation."""
    if claim.on_behalf_of is None:
        if not signs_unaided:
            raise _refused("author", f"{claim.identity!r} signed an event stamped for {author!r} and declared no delegation")
    elif claim.identity not in delegators:
        raise _refused("delegation", f"{claim.identity!r} is not an identity that may sign for another subject")
    elif claim.on_behalf_of != author:
        raise _refused("author", f"{claim.identity!r} declared a delegation for {claim.on_behalf_of!r} on an event stamped for {author!r}")


def _check_claim(claim: Signature, event: Mapping[str, Any], *, signers: frozenset[str], delegators: frozenset[str]) -> None:
    """The checks on an OpenLineage event that need no key."""
    _check_claimed_signer(claim, signers=signers)
    author = author_of(event)
    _check_authorship(claim, author, signs_unaided=claim.identity == author, delegators=delegators)


def _check_control_claim(claim: Signature, envelope: Mapping[str, Any], *, signers: frozenset[str], delegators: frozenset[str]) -> None:
    """The checks on a control event that need no key."""
    _check_claimed_signer(claim, signers=signers)
    person = _person_actor(envelope)
    _check_authorship(claim, person, signs_unaided=person is None, delegators=delegators)


def _raw_signature(text: str) -> bytes:
    """The 64 signature bytes, read only from their canonical spelling.

    The signature does not cover this text. A second accepted spelling would let anyone make a different copy of a valid
    event, and a byte-for-byte replay check would take it for a new one.
    """
    if _SIGNATURE_TEXT.fullmatch(text) is None:
        raise _refused("encoding", "the signature is not 86 base64url characters")
    try:
        return base64.b64decode(text, altchars=b"-_", validate=True, padded=False, canonical=True)
    except binascii.Error as exc:
        raise _refused("encoding", "the signature is not the canonical base64url spelling") from exc


def _raw_public_key_named(listed: Iterable[str], kid: str) -> bytes | None:
    """The listed key whose id is `kid`. An entry that is no key is skipped, so it cannot hide the others."""
    for entry in listed:
        try:
            raw = _decode_nkey(entry, prefix=_PUBLIC_PREFIX, text_length=_PUBLIC_TEXT_LENGTH, what="NKEY public key")
        except TypeError, ValueError:
            continue
        if _kid_of(raw) == kid:
            return raw
    return None


def _published_raw_key(claim: Signature, source: PublicKeySource) -> bytes:
    """The public key the signature names, read again once when the first read does not list it (a key just rotated).

    Call it only for an identity already checked against the signers: the event chose it, and it becomes part of a path in
    the secret store.
    """
    for read in (source.published, source.refresh):
        listed = read(claim.identity)
        if not listed:
            raise KeySourceUnavailableError(f"no public keys are published for {claim.identity!r}")
        raw = _raw_public_key_named(listed, claim.kid)
        if raw is not None:
            return raw
    raise _refused("kid", f"no key {claim.identity!r} publishes has key id {claim.kid}")


@contextmanager
def _unexpected_is_a_refusal() -> Generator[None]:
    """Turn any other exception into a refusal, or an event crafted to raise one would be delivered again and again.

    Never read keys inside this: a key source that fails is no refusal.
    """
    try:
        yield
    except SignatureError:
        raise
    except Exception as exc:
        raise _refused("error", f"verifying the signature failed unexpectedly ({type(exc).__name__})") from exc


def _ed25519_verifies(raw_public: bytes, signature: bytes, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(raw_public).verify(signature, message)
    except InvalidSignature:
        return False
    return True


def _check_signature(unsigned: Mapping[str, Any], raw_public: bytes, signature: bytes, *, canon: int) -> None:
    """Refuse a `signature` that does not verify over `unsigned`, the event without the signature's value."""
    try:
        message = _CANONS[canon](unsigned)
    except CanonError as exc:
        raise _refused("uncanonical", f"the event has no canonical form: {exc}") from exc
    if not _ed25519_verifies(raw_public, signature, message):
        raise _refused("signature", "the signature does not verify against the published key")


def verify_signature(event: Mapping[str, Any], *, source: PublicKeySource, signers: frozenset[str], delegators: frozenset[str]) -> VerifiedSignature:
    """Verify an OpenLineage event's signature against the keys its signer publishes.

    Everything that needs no key is checked before `source` is read. A signer that is not the author must declare the
    author in `onBehalfOf` and be one of `delegators`, and an event that names no author is refused. An empty `signers`
    refuses every event.

    Raises:
        UnsignedEventError: The event carries no signature.
        SignatureRefusedError: The signature cannot be accepted, for its `reason`. This is final.
        KeySourceUnavailableError: The keys could not be read. Verify the event again later.
    """
    with _unexpected_is_a_refusal():
        claim, holder = _read_signature(event)
        _check_claim(claim, event, signers=signers, delegators=delegators)
        raw_signature = _raw_signature(claim.value)
    raw_public = _published_raw_key(claim, source)
    with _unexpected_is_a_refusal():
        _check_signature(_without_signature_value(event, holder), raw_public, raw_signature, canon=claim.canon)
    return VerifiedSignature(identity=claim.identity, kid=claim.kid, on_behalf_of=claim.on_behalf_of)


def verify_control_signature(envelope: Mapping[str, Any], *, source: PublicKeySource, signers: frozenset[str], delegators: frozenset[str]) -> VerifiedSignature:
    """Verify a control event's signature against the keys its signer publishes, in the order `verify_signature` does.

    When the `actor` is a person (`user:...`), the signer must be one of `delegators` and declare the whole actor in
    `onBehalfOf`. For any other actor, or none, the signer declares no delegation.

    `signers` are the identities that may sign this event's action. A delegator that is not among them may sign nothing.

    Raises:
        UnsignedEventError: The event carries no signature.
        SignatureRefusedError: The signature cannot be accepted, for its `reason`. This is final.
        KeySourceUnavailableError: The keys could not be read. Verify the event again later.
    """
    with _unexpected_is_a_refusal():
        claim = _read_control_signature(envelope)
        _check_control_claim(claim, envelope, signers=signers, delegators=delegators)
        raw_signature = _raw_signature(claim.value)
    raw_public = _published_raw_key(claim, source)
    with _unexpected_is_a_refusal():
        _check_signature(_control_without_signature_value(envelope), raw_public, raw_signature, canon=claim.canon)
    return VerifiedSignature(identity=claim.identity, kid=claim.kid, on_behalf_of=claim.on_behalf_of)


__all__ = [
    "MAX_NESTING",
    "SIGNATURE_FACET",
    "SIGNATURE_FACET_SCHEMA_URL",
    "CanonError",
    "KeySourceUnavailableError",
    "PublicKeySource",
    "RefusalReason",
    "Signature",
    "SignatureError",
    "SignatureRefusedError",
    "SigningKey",
    "UnsignedEventError",
    "VerifiedSignature",
    "attach_control_signature",
    "attach_signature",
    "author_of",
    "canon_2",
    "control_signature_of",
    "parse_published_keys",
    "signature_of",
    "verify_control_signature",
    "verify_signature",
]
