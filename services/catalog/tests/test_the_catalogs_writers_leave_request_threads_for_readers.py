"""The catalog refuses to start with write limits that would keep reads, or the largest write, from ever being served.

A bulk write holds a thread while it commits, and a commit waiting for its turn holds another, so a pool they could fill
leaves no thread for a read. A pool given no size is anyio's own, which the catalog does not judge.
"""

import pytest
from pydantic import ValidationError

from catalog.core.config import COMMIT_TURN_THREAD_WAITERS, Settings


@pytest.mark.parametrize(
    ("threads", "writes"),
    [
        pytest.param("16", str(16 - COMMIT_TURN_THREAD_WAITERS - 1), id="writers-one-thread-short-of-the-pool"),
        pytest.param(None, "0", id="a-pool-the-catalog-is-given-no-bound-for"),
    ],
)
def test_a_pool_that_keeps_a_thread_from_its_writers_is_taken(threads: str | None, writes: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANCE_MAX_CONCURRENT_WRITES", writes)
    if threads is not None:
        monkeypatch.setenv("LANCE_REQUEST_THREADS", threads)

    settings = Settings()

    assert (settings.request_threads, settings.max_concurrent_writes) == (int(threads) if threads else None, int(writes))


@pytest.mark.parametrize(
    ("limits", "refusal"),
    [
        pytest.param(
            {"LANCE_REQUEST_THREADS": "16", "LANCE_MAX_CONCURRENT_WRITES": str(16 - COMMIT_TURN_THREAD_WAITERS)},
            "must stay below LANCE_REQUEST_THREADS",
            id="writers-reach-the-pool",
        ),
        pytest.param({"LANCE_REQUEST_THREADS": "16", "LANCE_MAX_CONCURRENT_WRITES": "0"}, "admits every write at once", id="no-cap-on-writes"),
        pytest.param(
            {"LANCE_MAX_BODY_BYTES": "1000", "LANCE_MAX_CONCURRENT_WRITE_BYTES": "999"},
            "must be at least LANCE_MAX_BODY_BYTES",
            id="the-largest-write-is-past-the-bytes",
        ),
    ],
)
def test_write_limits_that_would_never_serve_a_request_are_refused(limits: dict[str, str], refusal: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in limits.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError, match=refusal):
        Settings()
