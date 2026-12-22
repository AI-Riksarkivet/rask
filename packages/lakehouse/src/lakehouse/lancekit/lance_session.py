"""Opening Lance datasets through a session whose caches have a size limit.

A process shares one session (`lance_session`), which is thread-safe. A dataset's new versions are never served stale, but
a version whose files have been deleted can still be answered from the cache. A read that must show what storage holds
now therefore opens on a `fresh_session`.
"""

import logging
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Final

import lance


if TYPE_CHECKING:
    from lance_namespace import LanceNamespace


__all__ = [
    "affordable_cache_bytes",
    "cache_budget_bytes",
    "fresh_session",
    "lance_session",
    "open_dataset",
]


#: Where a container reads its own memory limit, under cgroup v2 and v1.
_CGROUP_V2 = Path("/sys/fs/cgroup/memory.max")
_CGROUP_V1 = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")

#: The share of the container's memory for Lance caches. The caches may exceed their limits for a while and the process
#: needs memory of its own, so keep it below a half.
_DEFAULT_CACHE_FRACTION = 0.4


log = logging.getLogger(__name__)


def cache_budget_bytes(*, fraction: float = _DEFAULT_CACHE_FRACTION) -> int | None:
    """The bytes this container can spend on caches, or `None` when it has no memory limit.

    The limit is read at each call, because Kubernetes can resize a running pod.
    """
    for path in (_CGROUP_V2, _CGROUP_V1):
        try:
            raw = path.read_text().strip()
        except OSError:
            continue
        if raw == "max":
            return None
        try:
            limit = int(raw)
        except ValueError:
            continue
        # cgroup v1 says "unlimited" with a number near 2^63.
        if limit <= 0 or limit >= (1 << 62):
            return None
        return int(limit * fraction)
    return None


def affordable_cache_bytes(metadata_cache_bytes: int, index_cache_bytes: int, *, fraction: float = _DEFAULT_CACHE_FRACTION) -> tuple[int, int]:
    """The two cache sizes, both reduced in proportion when the container cannot afford their sum."""
    budget = cache_budget_bytes(fraction=fraction)
    requested = metadata_cache_bytes + index_cache_bytes
    if budget is None or requested <= budget:
        return metadata_cache_bytes, index_cache_bytes
    scale = budget / requested
    metadata, index = int(metadata_cache_bytes * scale), int(index_cache_bytes * scale)
    _log_clamp(requested, metadata + index, budget, fraction=fraction)
    return metadata, index


@cache
def _log_clamp(requested: int, granted: int, budget: int, *, fraction: float) -> None:
    """Log, once for each set of numbers, that the configured caches were reduced."""
    log.info(
        "lance_cache_clamped_to_container",
        extra={"requested_bytes": requested, "granted_bytes": granted, "container_budget_bytes": budget, "fraction": fraction},
    )


@cache
def lance_session(metadata_cache_bytes: int, index_cache_bytes: int) -> lance.Session:
    """The process's shared session for these cache sizes."""
    return lance.Session(
        metadata_cache_size_bytes=metadata_cache_bytes,
        index_cache_size_bytes=index_cache_bytes,
    )


_EVIDENCE_CACHE_BYTES: Final = 8 << 20


def fresh_session() -> lance.Session:
    """A new session, for a read that must show what storage holds now, such as an erasure's check.

    Its caches are 8 MiB each and are not part of the shared budget, since several such reads may run at once.
    """
    return lance.Session(metadata_cache_size_bytes=_EVIDENCE_CACHE_BYTES, index_cache_size_bytes=_EVIDENCE_CACHE_BYTES)


def open_dataset(
    uri: str | None = None,
    *,
    session: lance.Session,
    storage_options: dict[str, str] | None = None,
    version: int | str | None = None,
    namespace_client: LanceNamespace | None = None,
    table_id: list[str] | None = None,
) -> lance.LanceDataset:
    """Open a dataset through `session`. Use this and never `lance.dataset`.

    Without a session Lance gives each open caches of up to 1 GiB for metadata and 6 GiB for indices.
    """
    return lance.dataset(  # noqa: TID251 — the one opener
        uri, version=version, storage_options=storage_options, session=session, namespace_client=namespace_client, table_id=table_id
    )
