"""Nothing the product chart renders names a client of the lakehouse; the console is the lakehouse's own.

Every string of every rendered object is searched, keys included. An object behind a switch none of the overlays turns on,
and NOTES.txt, are not seen.
"""

import re
from collections.abc import Iterator
from typing import Any

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, PROD_ARGS, REPO, render


_OVERLAYS: dict[str, tuple[str, ...]] = {
    "default": DEFAULT_ARGS,
    "deployed": (
        "--set",
        "image.localImages=true",
        "-f",
        str(REPO / "deploy/values-local.yaml"),
    ),
    "prod": PROD_ARGS,
}

#: What names each client in a rendered string. `search` and `compute` alone also occur in names that are no client's
#: (`search_path`), so those two are matched by their own objects, identities and routes.
_CLIENTS: dict[str, re.Pattern[str]] = {
    "annotator": re.compile(r"annotator|-assist"),
    "media": re.compile(r"viewer|rask-search|sa-search|media-s3|media-corpus|/api/explorer|corpus", re.IGNORECASE),
    "flows": re.compile(r"\bflows\b"),
    "zones": re.compile(r"\bweb-(?!console\b)[a-z]+\b|rask-web\b|sa-web\b|frontend-session|oidc-client|RASK_EDGE_URL|SESSION_SECRET"),
    "compute": re.compile(r"^compute$|[-_]compute\b|\bcompute[-_]|\bcompute (?:fixture|service|release)|/api/(?:ray|serve)\b", re.IGNORECASE),
    "ray": re.compile(r"(?<![a-z])ray(?![a-z])|kuberay|ray(?:auth|dashboard|cluster|service|job)", re.IGNORECASE),
    "kueue": re.compile(r"kueue", re.IGNORECASE),
    "table-maintenance": re.compile(r"table-maintenance", re.IGNORECASE),
    "hf": re.compile(r"hf[-_]?token|hugging\s*face", re.IGNORECASE),
    # NATS's reply subjects (`_INBOX.>`) and the S3 action `s3:GetBucketNotification` are no client's.
    "notifications": re.compile(r"(?<!GetBucket)notification|(?<![_a-z])inbox|mailpit", re.IGNORECASE),
}


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    """Every string in a rendered object, keys included, with the path it sits at."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield f"{path}.{key}", str(key)
            yield from _strings(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


@pytest.mark.parametrize("overlay", list(_OVERLAYS))
def test_nothing_the_product_chart_renders_names_a_client(overlay: str) -> None:
    docs = render(*_OVERLAYS[overlay])
    named = sorted(
        f"{client}: {doc.get('kind')}/{doc.get('metadata', {}).get('name')} {path}: {value[:120]!r}"
        for doc in docs
        for path, value in _strings(doc, "")
        for client, names_it in _CLIENTS.items()
        if names_it.search(value)
    )
    assert named == [], "the product chart renders a client's object, scope, identity or secret:\n" + "\n".join(named)
