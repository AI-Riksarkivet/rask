"""The scheme of an object-store endpoint, read by one rule for Lance and pyarrow.

Import only the standard library here: settings modules use this, and must not load pyarrow.
"""

from urllib.parse import urlsplit


def endpoint_scheme(endpoint: str) -> str:
    """The scheme of `endpoint`, lowercased; `https` for an empty one, which is AWS's own."""
    return urlsplit(endpoint).scheme if endpoint else "https"


def allow_http_for(endpoint: str) -> str:
    """The `allow_http` storage option for `endpoint`: `"true"` only when its scheme is `http`."""
    return "true" if endpoint_scheme(endpoint) == "http" else "false"


__all__ = [
    "allow_http_for",
    "endpoint_scheme",
]
