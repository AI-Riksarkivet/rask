"""A maintenance window refuses writes, serves reads and holds the catalog's timers, which write too.

The Lance Namespace serves most reads as POST, so a POST is classified by the action of the route it matches. The path's
text cannot decide, because its last segment may be a name a caller chose, as in `DELETE /management/v1/projects/list`.
"""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from catalog.api.timers import TIMERS_STATE
from catalog.services.timer_windows import Outcome, Timer
from tests.app_state import app_of


#: Reads on both mounts. A vend at the read tier is one, a vend at the write tier is not.
READS = [
    ("POST", "/v1/table/pages/describe"),
    ("POST", "/v1/table/pages/count_rows"),
    ("POST", "/management/v1/table/pages/changes"),
    ("POST", "/management/v1/table/pages/credentials?tier=read"),
    # Reads a tag's version, though the path ends in a word the write doors use too.
    ("POST", "/v1/table/pages/tags/version"),
    ("POST", "/management/v1/access/list-objects"),
    ("POST", "/management/v1/access/expand"),
    ("GET", "/management/v1/projects"),
]

#: Writes on both mounts.
WRITES = [
    ("POST", "/v1/table/pages/insert"),
    # A name holding `?`, where a path cut at the `?` would match another route.
    ("POST", "/v1/namespace/describe%3F/create"),
    ("POST", "/management/v1/table/pages/erasure"),
    ("POST", "/management/v1/warehouses"),
    ("POST", "/management/v1/table/pages/credentials?tier=write"),
    # A reclaim session deletes a trashed table's bytes, though its door ends in the vend's word.
    ("POST", "/management/v1/trash/table/5d0a6c0e-7c1b-4e0a-9f4e-3b1f6f0c2a55/credentials"),
    # An action nobody has classified, and a path no route matches, are refused as writes.
    ("POST", "/v1/table/pages/some_future_operation"),
    # A DELETE of an object named like a read action, and like the vend door at the read tier.
    ("DELETE", "/management/v1/projects/list"),
    ("DELETE", "/management/v1/projects/credentials?tier=read"),
]


@contextmanager
def _catalog_in_a_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> Generator[TestClient]:
    """The catalog in a maintenance window, with `env` set besides."""
    for name, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_MAINTENANCE_READ_ONLY": "true",
        **env,
    }.items():
        monkeypatch.setenv(name, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        get_settings.cache_clear()


@pytest.fixture
def read_only_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    with _catalog_in_a_window(monkeypatch, tmp_path) as client:
        yield client


@pytest.mark.parametrize(("method", "path"), READS)
def test_a_request_that_only_reads_survives_a_maintenance_window(read_only_catalog: TestClient, method: str, path: str) -> None:
    response = read_only_catalog.request(method, path, json={} if method == "POST" else None)
    assert response.status_code != 503, f"{method} {path} is a READ — refusing it makes the catalog unreadable, not read-only: {response.text}"


@pytest.mark.parametrize(("method", "path"), WRITES)
def test_a_request_that_writes_is_refused_through_the_window(read_only_catalog: TestClient, method: str, path: str) -> None:
    response = read_only_catalog.request(method, path, json={})
    body = response.json()
    answered = (response.status_code, body.get("code"), body.get("title"), body.get("type"), response.headers.get("Retry-After"))
    assert answered == (503, 17, "MaintenanceMode", "https://lance.org/problems/maintenance", "60"), (
        f"{method} {path} writes and must not pass a read-only window: {response.text}"
    )


#: A period for every catalog timer, since one without a period does not run.
TIMER_PERIODS = {
    f"LANCE_{timer}_PERIOD_SECONDS": "60"
    for timer in ("EVENTS_RELAY", "ERASURE_RELEASE", "COMMIT_RECONCILE", "MANIFEST_RECLAIM", "DECLARATION_CONVERGE", "OWED_STEPS", "IDEMPOTENCY_EXPIRY")
}


@pytest.mark.usefixtures("relay_on_its_timer")
def test_every_catalog_timer_is_held_through_the_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with _catalog_in_a_window(monkeypatch, tmp_path, **TIMER_PERIODS) as client:
        timers: dict[str, Timer] = getattr(app_of(client).state, TIMERS_STATE)
        assert client.portal is not None
        turns = {name: client.portal.call(timer.turn).outcome for name, timer in timers.items()}

    assert turns == dict.fromkeys(turns, Outcome.HELD)
    assert len(turns) == len(TIMER_PERIODS)
