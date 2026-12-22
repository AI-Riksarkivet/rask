"""Whether a warehouse's object-store endpoint is the estate's own, and the refusal when it is not.

The catalog signs every store call with the estate's one credential. A warehouse naming another store would have it send
signed requests to a host a project admin chose, so such an endpoint is refused before anything connects.
"""

import logging
from typing import Final
from urllib.parse import urlsplit

from lance_namespace import UnsupportedOperationError


log = logging.getLogger(__name__)

#: The port a scheme implies, so `http://store` and `http://store:80` compare equal.
_DEFAULT_PORTS: Final = frozendict({"http": 80, "https": 443})


def _comparable(endpoint: str) -> tuple[str, str, int, str] | None:
    """`(scheme, host, port, path)`, or `None` for an endpoint with credentials, a query, a fragment or no valid port."""
    parts = urlsplit(endpoint.strip())
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment or not parts.hostname:
        return None
    port = port if port is not None else _DEFAULT_PORTS.get(parts.scheme)
    if port is None:
        return None
    return parts.scheme, parts.hostname.rstrip("."), port, parts.path.rstrip("/")


def names_the_estate_store(endpoint: str | None, *, estate: str) -> bool:
    """Whether `endpoint` is absent or another spelling of `estate`.

    An empty `estate` is AWS itself, and then every explicit endpoint counts as another store.
    """
    if not endpoint:
        return True
    mine = _comparable(endpoint)
    return mine is not None and bool(estate) and mine == _comparable(estate)


def require_estate_store(endpoint: str | None, *, estate: str, subject: str) -> None:
    """Refuse an operation on `subject` whose store is not the estate's.

    The refused endpoint is logged and left out of the answer: the caller may be a reader who was never shown it.

    Raises:
        UnsupportedOperationError: `endpoint` names a store other than `estate` (406).
    """
    if names_the_estate_store(endpoint, estate=estate):
        return
    log.warning("warehouse_foreign_store_refused", extra={"subject": subject, "endpoint": endpoint})
    raise UnsupportedOperationError(
        f"{subject} is reached at an object store other than the estate's, and the catalog consumes no per-warehouse "
        "credential, so it refuses to sign with the estate's own key toward that store. Re-POST the warehouse with "
        '`"endpoint": ""` to return it to the estate\'s store, or delete it.'
    )
