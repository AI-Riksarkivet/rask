"""Object-store compare-and-swap (conditional-write) validation — the load-bearing assumption behind
Lance commit safety.

Every Lance commit publishes ``_versions/N.manifest`` with put-if-not-exists (``If-None-Match: *``); the
format REQUIRES the store to guarantee exactly ONE writer wins that race (``lance_docs/lance/format/table/transaction.md:15-22`` §
Storage Primitives). A store that silently IGNORES the header accepts both PUTs and silently loses a
commit — a failure mode seen in the wild (GCS S3-interop), invisible to a single-writer smoke test. This
suite is the contended-writer harness that actually catches it, run against the DEPLOYED store (RustFS).

Three tiers, asserting DATA invariants (winner counts / row counts), not exception names — no S3 error
name is contractual:
  1. conditional-PUT pre-flight — a second ``If-None-Match: *`` PUT of a live key must be REJECTED (412);
  2. 8-thread barrier-gated contended-key stress — exactly ONE winner per round (the silent-ignore detector);
  3. 8-process Lance ``append`` stress — Append⊥Append never logically conflicts, so ALL writers must land
     (800/800 rows) — proving Lance's real manifest-CAS commit path survives contention on this store.

Run: ``make e2e-cas`` (port-forwards RustFS + sets LANCE_E2E_S3_*). Writes under ``__cas_stress/``:
maintenance's discovery skips ``__`` prefixes, so this never collides with the lakehouse or gets GC'd.
"""

import multiprocessing
import os
import pathlib
import threading
import uuid
from concurrent.futures import ProcessPoolExecutor

import boto3
import lance
import pyarrow as pa
import pytest
from botocore.config import Config
from cas_append_worker import append_rows
from liveness import skip_unless_live
from store_identity import store_options

from lakehouse.storage.errors import PreconditionFailedError, store_call


ENDPOINT = os.environ.get("LANCE_E2E_S3_ENDPOINT", "")
BUCKET = os.environ.get("LANCE_E2E_S3_BUCKET", "lance-catalog")
PREFIX = "__cas_stress"

pytestmark = [pytest.mark.e2e, pytest.mark.cas]


def _s3():
    access_key, secret_key, session_token = store_options(ENDPOINT).credential_in_clear()
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=session_token,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )


def _storage_options() -> dict[str, str]:
    # Same keys the app passes to lance (the catalog and maintenance config.storage_options), plus a very high AIMD
    # ceiling so Lance's client-side rate limiter can't throttle (and thereby serialize) the concurrent
    # writers — that would mask a store silently dropping the conditional-put header (lance_docs/lance/guide/performance.md § Cloud Store Throttling).
    return {**store_options(ENDPOINT).in_clear(), "lance_aimd_max_rate": "100000"}


@pytest.fixture(scope="module")
def s3():
    if not ENDPOINT:
        pytest.skip("set LANCE_E2E_S3_ENDPOINT (see module docstring / make e2e-cas)")
    client = _s3()
    skip_unless_live(ENDPOINT, what=f"the bucket {BUCKET!r}", probe=lambda _url, _timeout: client.head_bucket(Bucket=BUCKET))
    return client


# ── Tiers 1 and 2 ─ a conditional PUT is write-once, and one key contended 8-way has one winner ─────── #


def _create(s3, key: str, body: bytes) -> None:
    with store_call(f"create {key}"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=body, IfNoneMatch="*")


def test_a_put_if_absent_is_write_once(s3) -> None:
    run = f"{PREFIX}/preflight-{uuid.uuid4().hex}"
    try:
        _create(s3, f"{run}/key", b"first")
        with pytest.raises(PreconditionFailedError):
            _create(s3, f"{run}/key", b"second")
    finally:
        _wipe_prefix(s3, run)


def test_a_contended_put_if_absent_has_exactly_one_winner(s3) -> None:
    """8 barrier-gated threads a round, 5 rounds: a store that silently drops the conditional header passes the
    pre-flight above only by luck of timing, and fails HERE. The winner count is asserted, not exception names."""
    run = f"{PREFIX}/contended-{uuid.uuid4().hex}"
    try:
        for round_ in range(5):
            key = f"{run}/{round_}"
            barrier = threading.Barrier(8)
            outcomes: list[str] = []
            lock = threading.Lock()

            def attempt(worker: int, key: str = key, barrier: threading.Barrier = barrier, outcomes: list[str] = outcomes, lock: threading.Lock = lock) -> None:
                barrier.wait()
                try:
                    _create(s3, key, str(worker).encode())
                    result = "won"
                except PreconditionFailedError:
                    result = "lost"
                with lock:
                    outcomes.append(result)

            threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert outcomes.count("won") == 1, f"expected exactly one winner, got {outcomes}"
    finally:
        _wipe_prefix(s3, run)


# ── Tier 3 ─ concurrent Lance appends all land (real manifest-CAS commit path) ─────────────────── #


def test_concurrent_lance_appends_all_land(s3) -> None:
    """8 processes each append 100 rows to one dataset. Append⊥Append never LOGICALLY conflicts
    (lance_docs/lance/format/table/transaction.md — conflict matrix), but every commit still contends on the manifest CAS; each loser
    rebases and retries. On a CAS-honoring store all 8 land → 800 rows. On a store that drops the header,
    two commits take the same version → an append is silently lost → < 800 rows (or a corrupt manifest)."""
    run = f"{PREFIX}/appendtest-{uuid.uuid4().hex}"  # per-run isolation so overlapping runs never collide
    uri = f"s3://{BUCKET}/{run}"
    so = _storage_options()
    workers, per = 8, 100
    try:
        # Seed an EMPTY dataset (v1) so all 8 workers are pure appends — concurrent CREATEs would be Overwrite
        # races (which DO conflict). data_storage_version=2.2 + stable row ids per the §0 cascade-write rule;
        # the appends inherit both (create-time-only).
        lance.write_dataset(
            pa.table({"id": pa.array([], type=pa.int64())}),
            uri,
            mode="create",
            storage_options=so,
            data_storage_version="2.2",
            enable_stable_row_ids=True,
        )
        # spawn (not fork): lance holds its own threads and is NOT fork-safe — a forked child can deadlock.
        # A SPAWNED child re-imports this module to unpickle the work item, and it cannot on its own:
        # the repo runs `--import-mode=importlib`, so this suite is imported as a top-level module from
        # a directory on NO default sys.path (`tests/e2e-py` is not even a legal package name — the
        # hyphen). The child died `ModuleNotFoundError: No module named 'tests'`, which reads as a
        # missing dependency rather than a missing path.
        #
        # PYTHONPATH, not an `initializer=`: the initializer is a function IN THIS MODULE, so the child
        # must already be able to import it to run it — the unpickle fails first, inside spawn's own
        # bootstrap. PYTHONPATH is applied by the interpreter at startup, before any of that, and spawn
        # inherits the parent's environment.
        #
        # Fork would sidestep all of it and must not be used: lance holds its own threads and a forked
        # child can deadlock, which is why spawn was chosen here in the first place.
        here = pathlib.Path(__file__).resolve()
        inherited = os.environ.get("PYTHONPATH", "")
        os.environ["PYTHONPATH"] = os.pathsep.join([str(here.parent), str(here.parents[2]), *([inherited] if inherited else [])])
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            # A SPAWNED child re-imports this module to unpickle `_append_rows`, and it cannot: the repo
            # runs `--import-mode=importlib`, so the suite is imported as a top-level module from a
            # directory that is on NO default sys.path (and `tests/e2e-py` is not even a legal package
            # name — the hyphen). The child died with `ModuleNotFoundError: No module named 'tests'`
            # while unpickling the call item, which reads as a missing dependency rather than a path.
            # The initializer runs before the queue is drained, so restoring the two paths there is
            # enough. Fork would sidestep it and must not be used: lance holds its own threads and a
            # forked child can deadlock — the reason spawn was chosen in the first place.
        ) as pool:
            list(pool.map(append_rows, [(uri, so, i * per, per) for i in range(workers)]))

        ds = lance.dataset(uri, storage_options=so)
        assert ds.count_rows() == workers * per, "an append was silently lost — the store did not enforce CAS"
        assert set(ds.to_table().column("id").to_pylist()) == set(range(workers * per)), "row set is wrong — a commit clobbered another's data"
        # Exactly one version per successful commit: v1 seed + 8 appends = 9. More would mean a phantom
        # double-commit; fewer means a lost append — either way a CAS violation Lance's retry couldn't hide.
        assert len(ds.versions()) == workers + 1, f"expected {workers + 1} versions, got {len(ds.versions())}"
    finally:
        _wipe_prefix(s3, run)


def _wipe_prefix(s3, prefix: str) -> None:
    """Delete every object under ``prefix`` (best-effort test cleanup)."""
    token = None
    while True:
        kw = {"Bucket": BUCKET, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        listing = s3.list_objects_v2(**kw)
        objects = [{"Key": o["Key"]} for o in listing.get("Contents", [])]
        if objects:
            s3.delete_objects(Bucket=BUCKET, Delete={"Objects": objects})
        token = listing.get("NextContinuationToken")
        if not token:
            break
