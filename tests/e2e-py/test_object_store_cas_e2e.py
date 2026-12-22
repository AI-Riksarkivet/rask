"""The deployed object store lets exactly one of several racing conditional puts win.

A Lance commit puts its manifest with `If-None-Match: *` and relies on one writer winning
(`lance_docs/lance/format/table/transaction.md`, Storage Primitives). A store that ignores the header accepts both puts
and loses a commit without an error. `make e2e-cas` sets `LANCE_E2E_S3_ENDPOINT` and the other `LANCE_E2E_S3_*` variables.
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

from lakehouse.storage.errors import PreconditionFailedError, WriteConflictError, store_call


ENDPOINT = os.environ.get("LANCE_E2E_S3_ENDPOINT", "")
BUCKET = os.environ.get("LANCE_E2E_S3_BUCKET", "lance-catalog")
#: Maintenance's discovery skips prefixes that start with `__`, so it leaves these tables alone.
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
    # With a high ceiling Lance's client-side rate limiter cannot serialize the concurrent writers, which would hide a
    # store that ignores the conditional header.
    return {**store_options(ENDPOINT).in_clear(), "lance_aimd_max_rate": "100000"}


@pytest.fixture(scope="module")
def s3():
    if not ENDPOINT:
        pytest.skip("set LANCE_E2E_S3_ENDPOINT (see module docstring / make e2e-cas)")
    client = _s3()
    skip_unless_live(ENDPOINT, what=f"the bucket {BUCKET!r}", probe=lambda _url, _timeout: client.head_bucket(Bucket=BUCKET))
    return client


def _create(s3, key: str, body: bytes) -> None:
    with store_call(f"create {key}"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=body, IfNoneMatch="*")


def test_a_contended_put_if_absent_has_exactly_one_winner(s3) -> None:
    """Eight threads put the same key at once, in five rounds. A store that ignores the conditional header lets all win."""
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
                except PreconditionFailedError, WriteConflictError:
                    result = "lost"
                with lock:
                    outcomes.append(result)

            threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert sorted(outcomes) == ["lost"] * 7 + ["won"], f"expected one winner and seven refusals, got {outcomes}"
            # A put after the race has settled is refused too.
            with pytest.raises(PreconditionFailedError):
                _create(s3, key, b"late")
    finally:
        _wipe_prefix(s3, run)


def test_concurrent_lance_appends_all_land(s3, monkeypatch: pytest.MonkeyPatch) -> None:
    """Eight processes each append 100 rows to one dataset.

    Two appends never conflict, but they race for the next version's manifest, and Lance rebases and retries the loser.
    On a store that ignores the conditional header two commits take the same version and one append is lost.
    """
    run = f"{PREFIX}/appendtest-{uuid.uuid4().hex}"
    uri = f"s3://{BUCKET}/{run}"
    so = _storage_options()
    workers, per = 8, 100
    try:
        # Seeded empty so that every worker only appends: concurrent creates do conflict.
        lance.write_dataset(
            pa.table({"id": pa.array([], type=pa.int64())}),
            uri,
            mode="create",
            storage_options=so,
            data_storage_version="2.2",
            enable_stable_row_ids=True,
        )
        # The children are spawned, since Lance holds threads of its own and a forked child can deadlock. A spawned child
        # imports `cas_append_worker` to unpickle its work, and this directory is on no default path. PYTHONPATH reaches
        # it before that import; a pool `initializer` would run after it.
        here = pathlib.Path(__file__).resolve()
        inherited = os.environ.get("PYTHONPATH", "")
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(here.parent), str(here.parents[2]), *([inherited] if inherited else [])]))
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
        ) as pool:
            list(pool.map(append_rows, [(uri, so, i * per, per) for i in range(workers)]))

        ds = lance.dataset(uri, storage_options=so)
        assert ds.count_rows() == workers * per, "an append was silently lost — the store did not enforce CAS"
        assert set(ds.to_table().column("id").to_pylist()) == set(range(workers * per)), "row set is wrong — a commit clobbered another's data"
        # The seed and one version per append: fewer is a lost append, more is an append committed twice.
        assert len(ds.versions()) == workers + 1, f"expected {workers + 1} versions, got {len(ds.versions())}"
    finally:
        _wipe_prefix(s3, run)


def _wipe_prefix(s3, prefix: str) -> None:
    """Delete every object under `prefix`."""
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
