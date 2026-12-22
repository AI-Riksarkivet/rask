"""A listing's page size and page tokens, as the endpoints read them off a request."""

import base64
import binascii
import hashlib
import hmac
import secrets
from collections.abc import Callable
from typing import Annotated, Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from fastapi import Depends, Query, Request
from lance_namespace import InvalidInputError, ServiceUnavailableError
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_json

from catalog.api.signing_gate import commit_ids_of
from lakehouse.governed.signing_key import SigningKeyUnavailableError


#: The most rows a page holds, and the page a caller naming no `limit` gets. The spec lets a server answer fewer rows
#: than asked for with a `page_token`, so a larger `limit` is capped, never refused.
MAX_LIST_LIMIT: Final = 1000


def page_limit(limit: int | None) -> int:
    """The page size for a requested `limit`: capped at `MAX_LIST_LIMIT`, which is also the default.

    Raises:
        InvalidInputError: The limit is below 1. An empty page has no last row to make a token from, and an absent token
            would read as the end of the listing.
    """
    if limit is None:
        return MAX_LIST_LIMIT
    if limit < 1:
        raise InvalidInputError(f"limit must be at least 1, got {limit}")
    return min(limit, MAX_LIST_LIMIT)


async def list_limit(
    limit: Annotated[
        int | None,
        Query(
            ge=1,
            description=(
                f"The most results to answer. An absent limit, or one above {MAX_LIST_LIMIT}, answers at most "
                f"{MAX_LIST_LIMIT} results and a page_token that continues the listing. Zero and below "
                "are refused with 400."
            ),
        ),
    ] = None,
) -> int:
    """`page_limit` of the query's `limit`."""
    return page_limit(limit)


#: A listing's page size, from the query's `limit`.
ListLimit = Annotated[int, Depends(list_limit)]


def paginate_versions(versions: list[int], page_token: str | None, limit: int | None, *, descending: bool) -> tuple[list[int], str | None]:
    """One page of a table's version numbers, and the token of the next; `None` on the last.

    The token is the last version served.

    Raises:
        ValueError: `page_token` is not a version number.
    """
    ordered = sorted(versions, reverse=descending)
    if page_token:
        cursor = int(page_token)
        ordered = [version for version in ordered if (version < cursor if descending else version > cursor)]
    if limit is None or limit >= len(ordered):
        return ordered, None
    page = ordered[:limit]
    return page, (str(page[-1]) if page else None)


#: A sealed key is padded to a multiple of this, so that a token's length does not tell the length of a name.
_PADDED_TO: Final = 256

#: The key under which a process with no secret store seals its tokens. Another process refuses them.
_KEY_OF_THIS_PROCESS: Final = secrets.token_bytes(64)


class ListingTokens:
    """Seals the key a listing resumes after into its page token, and reads it back.

    Security: a listing may stop at an object the caller may not see, so its token must not be readable. A sealed key also
    needs no lookup, so a page follows on even when the object it stopped at is gone.
    """

    def __init__(self, key: Callable[[], bytes]) -> None:
        self._key = key

    def _cipher(self) -> AESSIV:
        try:
            held = self._key()
        except SigningKeyUnavailableError as exc:
            raise ServiceUnavailableError("the catalog holds no key to seal a page token with yet") from exc
        # A key of its own is derived, so that a token never stands for a run id made under the same secret.
        return AESSIV(hmac.new(held, b"listing-page-token", hashlib.sha512).digest() if held else _KEY_OF_THIS_PROCESS)

    def seal(self, listing: str, key: BaseModel | str | None) -> str | None:
        """The token that resumes `listing` after `key`; `None` once the listing is done.

        Raises:
            ServiceUnavailableError: The catalog's key has not been read yet.
        """
        if key is None:
            return None
        plain = to_json(key)
        padded = plain.ljust(-(-len(plain) // _PADDED_TO) * _PADDED_TO)
        return base64.urlsafe_b64encode(self._cipher().encrypt(padded, [listing.encode()])).decode()

    def read[K](self, listing: str, token: str | None, kind: type[K]) -> K | None:
        """The key a token resumes after; `None` for the first page.

        Raises:
            InvalidInputError: `listing` did not give `token`.
            ServiceUnavailableError: The catalog's key has not been read yet.
        """
        if not token:
            return None
        cipher = self._cipher()
        try:
            return TypeAdapter(kind).validate_json(cipher.decrypt(base64.urlsafe_b64decode(token.encode()), [listing.encode()]))
        except (InvalidTag, ValueError) as exc:
            raise InvalidInputError("page_token is no token this listing gave") from exc


async def listing_tokens(request: Request) -> ListingTokens:
    """What seals this catalog's page tokens. Every replica holds the same key, so any of them reads a token."""
    return ListingTokens(lambda: commit_ids_of(request).key())


ListingTokensDep = Annotated[ListingTokens, Depends(listing_tokens)]


def listing_token(key: BaseModel | None) -> str | None:
    """The page token that resumes a listing after `key`; `None` once the listing is done.

    Anyone can read it, so `key` must be one the caller was answered. A listing that leaves items out uses `ListingTokens`.
    """
    return None if key is None else base64.urlsafe_b64encode(key.model_dump_json().encode()).decode()


def read_listing_token[K: BaseModel](token: str | None, key: type[K]) -> K | None:
    """The key a page token resumes after; `None` for the first page.

    Raises:
        InvalidInputError: `token` is no token this listing gave.
    """
    if not token:
        return None
    try:
        return key.model_validate_json(base64.urlsafe_b64decode(token.encode()))
    except (binascii.Error, ValueError, ValidationError) as exc:
        raise InvalidInputError(f"page_token {token!r} is no token this listing gave") from exc
