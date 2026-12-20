"""A load drive of the lakehouse: many clients of the catalog's public doors at once, through the edge, and what each
request was answered (XC-244).

Every client is a stock caller: plain HTTP for the JSON and Arrow doors, stock pylance on the namespace for an append,
which commits through `version/create` on the credential the catalog vends. The drive goes through the cluster's Gateway
rather than the catalog's Service, whose `sessionAffinity: ClientIP` pins one host to one replica (measured 2026-11-16:
at 2 and 4 replicas the others sat at 0.01 CPU), so every replica takes its share.

A request is one :class:`Sample`: the door, when it started, how long it took and what it was answered. A stock append
is several requests inside pylance's own client, which this process cannot see one by one, so it is sampled as one
operation, `append`, answered 200 or the error pylance raised.
"""

import json
import random
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import lance
import lance_namespace
import pyarrow as pa
import requests
from byo_scenario import CLOSE_EACH_REQUEST, NamedRun
from chaos import CATALOG, RELEASE, kubectl
from pydantic import BaseModel, Field

from lakehouse.arrow_ipc import encode_arrow_stream


#: Rows each create seeds and each append adds: small, so a request's cost is the door's and not the bytes'.
ROWS_PER_WRITE = 100
#: The status a stock append is sampled with when pylance raised: no HTTP status reaches this process.
STOCK_CLIENT_FAILED = 0
#: What pylance raises when Lance's commit retries run out (`TooMuchWriteContention`). Lance checks its retry deadline before
#: each commit and never cancels one under way (`rust/lance-table-runtime/src/commit/retry.rs`, pylance 15.0.0), so an append
#: that raised it committed nothing: under load it is a refusal like a 429, and the leg holds it to having landed nothing.
GAVE_UP = "Too many concurrent writers"
#: Each door's share of the mixed workload, by weight. Reads outnumber writes, and every write declares its run and an
#: input, so provenance is written under load too.
MIX: dict[str, int] = {"describe": 20, "list": 10, "vend": 15, "feed": 10, "upstream": 5, "downstream": 5, "append": 25, "create": 10}


class Sample(BaseModel):
    """What one request was answered."""

    door: str
    #: Seconds since the drive started.
    started: float
    seconds: float
    status: int
    #: The problem body's `code`, when the answer carried one.
    code: int | None = None
    retry_after: bool = False
    table: str | None = None
    #: What a failed request said, kept short.
    detail: str | None = None
    #: A stock append whose commit Lance gave up on after its retry budget (:data:`GAVE_UP`), which commits nothing.
    gave_up: bool = False


class Commit(BaseModel):
    """One write the drive was answered 200 for: the table, the version it committed, the run it declared and how many
    inputs that run named (an append names the namespace's first table, a create none)."""

    table: str
    version: int
    run_id: str
    inputs: int


class DoorStats(BaseModel):
    """One door's numbers over a drive."""

    requests: int
    per_second: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    statuses: dict[int, int]
    codes: dict[int, int]


class Drive(BaseModel):
    """What one drive did and what it was answered."""

    workers: int
    seconds: float
    samples: list[Sample]
    #: The appends answered 200.
    commits: list[Commit]
    #: The creates answered 200, each committing its table's version 1 with rows, so announced as a write (LH-492).
    created: list[Commit]
    #: Tables a create was refused for: each must not exist after the drive.
    refused_creates: list[str]
    #: Tables a create's answer never reached the client for: each may exist, holding the create's rows and no more.
    unanswered_creates: list[str]
    #: Tables an append was given up on (:data:`GAVE_UP`), once per append: each must show no version it was not answered.
    abandoned: list[str]


def percentile(ordered: Sequence[float], q: float) -> float:
    """The ``q`` quantile (0 to 1) of the ascending ``ordered`` by the nearest-rank method; 0 for no values."""
    if not ordered:
        return 0.0
    rank = max(1, -(-round(q * 1000) * len(ordered) // 1000))
    return ordered[min(rank, len(ordered)) - 1]


def stats(samples: Iterable[Sample], seconds: float) -> dict[str, DoorStats]:
    """Each door's numbers over ``samples`` taken in a drive of ``seconds``."""
    by_door: dict[str, list[Sample]] = {}
    for sample in samples:
        by_door.setdefault(sample.door, []).append(sample)
    summary: dict[str, DoorStats] = {}
    for door, taken in sorted(by_door.items()):
        ordered = sorted(sample.seconds * 1000 for sample in taken)
        summary[door] = DoorStats(
            requests=len(taken),
            per_second=len(taken) / seconds,
            p50_ms=percentile(ordered, 0.50),
            p95_ms=percentile(ordered, 0.95),
            p99_ms=percentile(ordered, 0.99),
            statuses=dict(Counter(sample.status for sample in taken)),
            codes=dict(Counter(sample.code for sample in taken if sample.code is not None)),
        )
    return summary


def rows(count: int = ROWS_PER_WRITE) -> pa.Table:
    return pa.table({"id": pa.array(range(count), pa.int64()), "payload": pa.array([f"row-{i}" for i in range(count)])})


def table_id(name: str) -> list[str]:
    return name.split("$")


class Client:
    """One worker's caller of the doors, under one person's bearer, against the catalog behind the edge."""

    def __init__(self, catalog: str, bearer: str, principal: str) -> None:
        self.catalog = catalog
        self.bearer = bearer
        self.principal = principal
        self.http = requests.Session()
        self.http.headers["authorization"] = f"Bearer {bearer}"
        self.http.headers["connection"] = CLOSE_EACH_REQUEST

    def stock(self) -> lance_namespace.LanceNamespace:
        """The stock namespace client an outside pipeline gets, against the same edge."""
        return lance_namespace.connect(
            "rest", {"uri": self.catalog, "headers.Authorization": f"Bearer {self.bearer}", "headers.Connection": CLOSE_EACH_REQUEST}
        )


def _answered(door: str, started: float, clock: float, answer: requests.Response, table: str | None) -> Sample:
    code: int | None = None
    detail: str | None = None
    if answer.status_code >= 400:
        try:
            body = answer.json()
        except ValueError:
            detail = answer.text[:200]
        else:
            if isinstance(body, dict):
                code = body.get("code")
                detail = str(body.get("detail"))[:200]
    return Sample(
        door=door,
        started=started,
        seconds=time.monotonic() - clock,
        status=answer.status_code,
        code=code,
        retry_after="Retry-After" in answer.headers,
        table=table,
        detail=detail,
    )


class Workload:
    """The mixed workload over one namespace's tables: the doors a worker may call, and what the drive committed.

    Every table it starts with holds :data:`ROWS_PER_WRITE` rows at version 1, which each append names as its input.
    """

    def __init__(self, namespace: str, tables: Sequence[str], *, mix: dict[str, int] | None = None) -> None:
        self.namespace = namespace
        self.tables = list(tables)
        self.mix = mix or MIX
        self.commits: list[Commit] = []
        self.created: list[Commit] = []
        self.refused_creates: list[str] = []
        self.unanswered_creates: list[str] = []
        self.abandoned: list[str] = []
        self._lock = threading.Lock()

    def call(self, door: str, client: Client, chosen: random.Random, started: float) -> Sample:
        """Send one request to ``door`` about a table ``chosen`` picks; one whose answer never arrived (a timeout, a
        dropped connection) is sampled with :data:`STOCK_CLIENT_FAILED`, which the leg's checks count as unexpected."""
        clock = time.monotonic()
        with self._lock:
            table = chosen.choice(self.tables)
        try:
            return self._send(door, client, table, started, clock)
        except requests.RequestException as lost:
            return Sample(
                door=door,
                started=started,
                seconds=time.monotonic() - clock,
                status=STOCK_CLIENT_FAILED,
                table=table,
                detail=f"{type(lost).__name__}: {lost}"[:300],
            )

    def _send(self, door: str, client: Client, table: str, started: float, clock: float) -> Sample:
        named = quote(table, safe="")
        catalog = client.catalog
        match door:
            case "describe":
                answer = client.http.post(f"{catalog}/v1/table/{named}/describe", json={"id": table_id(table)}, timeout=60)
            case "list":
                answer = client.http.get(f"{catalog}/v1/namespace/{quote(self.namespace, safe='')}/table/list", params={"limit": 100}, timeout=60)
            case "warehouses":
                answer = client.http.get(f"{catalog}/v1/namespace/$/list", params={"limit": 1000}, timeout=60)
            case "vend":
                answer = client.http.post(
                    f"{catalog}/management/v1/table/{named}/credentials", params={"tier": "read"}, json={"id": table_id(table)}, timeout=60
                )
            case "feed":
                answer = client.http.get(f"{catalog}/management/v1/commit-events", params={"table": table, "limit": 100}, timeout=60)
            case "upstream" | "downstream":
                answer = client.http.get(f"{catalog}/management/v1/table/{named}/{door}", timeout=60)
            case "create":
                return self._create(client, started, clock)
            case "append":
                return self._append(client, table, started, clock)
            case _:
                raise ValueError(f"no door {door!r} in the workload")
        return _answered(door, started, clock, answer, table)

    def _create(self, client: Client, started: float, clock: float) -> Sample:
        table = f"{self.namespace}$t{uuid.uuid4().hex[:12]}"
        run = NamedRun(job="load-create")
        try:
            answer = client.http.post(
                f"{client.catalog}/v1/table/{quote(table, safe='')}/create",
                data=encode_arrow_stream(rows()),
                headers={"content-type": "application/vnd.apache.arrow.stream", **run.context()},
                timeout=60,
            )
        except requests.RequestException:
            with self._lock:
                self.unanswered_creates.append(table)
            raise
        with self._lock:
            if answer.status_code == 200:
                self.created.append(Commit(table=table, version=1, run_id=run.run_id, inputs=0))
                self.tables.append(table)
            else:
                self.refused_creates.append(table)
        return _answered("create", started, clock, answer, table)

    def _append(self, client: Client, table: str, started: float, clock: float) -> Sample:
        run = NamedRun(job="load-append", inputs=[{"table": table_id(self.tables[0]), "version": 1}])
        try:
            written = lance.write_dataset(
                rows(),
                namespace_client=client.stock(),
                table_id=table_id(table),
                mode="append",
                transaction_properties=run.transaction_properties(author=client.principal),
            )
        except Exception as failed:  # noqa: BLE001 — a stock client's refusal is a sample, judged by the leg's checks
            gave_up = GAVE_UP in str(failed)
            if gave_up:
                with self._lock:
                    self.abandoned.append(table)
            return Sample(
                door="append",
                started=started,
                seconds=time.monotonic() - clock,
                status=STOCK_CLIENT_FAILED,
                table=table,
                detail=f"{type(failed).__name__}: {failed}"[:300],
                gave_up=gave_up,
            )
        with self._lock:
            self.commits.append(Commit(table=table, version=written.version, run_id=run.run_id, inputs=1))
        return Sample(door="append", started=started, seconds=time.monotonic() - clock, status=200, table=table)


def drive(workload: Workload, clients: Sequence[Client], *, seconds: float, seed: int = 909) -> Drive:
    """Run ``workload`` with one thread per client for ``seconds``, each choosing its next door by the mix's weights."""
    doors, weights = zip(*workload.mix.items(), strict=True)
    samples: list[Sample] = []
    lock = threading.Lock()
    begun = time.monotonic()
    deadline = begun + seconds

    def work(index: int, client: Client) -> None:
        chosen = random.Random(seed + index)  # noqa: S311 — a seeded, repeatable mix of doors, not a secret
        while time.monotonic() < deadline:
            door = chosen.choices(doors, weights)[0]
            sample = workload.call(door, client, chosen, time.monotonic() - begun)
            with lock:
                samples.append(sample)

    # A workload may be driven more than once (the saturation leg's steps): each drive reports only what it did.
    already = (len(workload.commits), len(workload.created), len(workload.refused_creates), len(workload.unanswered_creates), len(workload.abandoned))
    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        for future in [pool.submit(work, index, client) for index, client in enumerate(clients)]:
            future.result()
    return Drive(
        workers=len(clients),
        seconds=time.monotonic() - begun,
        samples=samples,
        commits=workload.commits[already[0] :],
        created=workload.created[already[1] :],
        refused_creates=workload.refused_creates[already[2] :],
        unanswered_creates=workload.unanswered_creates[already[3] :],
        abandoned=workload.abandoned[already[4] :],
    )


def merged(drives: Sequence[Drive]) -> Drive:
    """The drives of one workload taken one after another, as one drive to judge."""
    return Drive(
        workers=max(d.workers for d in drives),
        seconds=sum(d.seconds for d in drives),
        samples=[s for d in drives for s in d.samples],
        commits=[c for d in drives for c in d.commits],
        created=[t for d in drives for t in d.created],
        refused_creates=[t for d in drives for t in d.refused_creates],
        unanswered_creates=[t for d in drives for t in d.unanswered_creates],
        abandoned=[t for d in drives for t in d.abandoned],
    )


def unexpected(samples: Iterable[Sample]) -> list[Sample]:
    """The answers the lakehouse must never give under load: any failure but a refusal of load, which is a 429 or a 503
    carrying `Retry-After` (the commit feed's seats, the write shed) or a stock append Lance gave up on (:data:`GAVE_UP`)."""
    return [s for s in samples if s.status != 200 and not s.gave_up and not (s.status in (429, 503) and s.retry_after)]


class PodCpu(BaseModel):
    """One pod's CPU over a window, from its cgroup's cumulative counter; ``None`` where the pod was gone at the end."""

    pod: str
    cores: float | None


def catalog_pods() -> list[str]:
    """The release's catalog pods now."""
    selector = f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/component=catalog"
    return kubectl("get", "pods", "-l", selector, "-o", "jsonpath={.items[*].metadata.name}").split()


#: The restart count :func:`restarts` reads for a pod that no longer exists, so a pod replaced under load is a change.
GONE = -1


def restarts(pods: Iterable[str]) -> dict[str, int]:
    """Each pod's containers' restart count, summed, or :data:`GONE` for a pod that no longer exists."""
    counted: dict[str, int] = {}
    for pod in pods:
        name, *restarted = kubectl(
            "get", "pod", pod, "--ignore-not-found", "-o", "jsonpath={.metadata.name} {.status.containerStatuses[*].restartCount}"
        ).split() or [""]
        counted[pod] = sum(int(n) for n in restarted) if name else GONE
    return counted


def helm_revision() -> str:
    """The release's deployed revision, read off Helm's own record of it."""
    return kubectl("get", "secret", "-l", f"owner=helm,name={RELEASE},status=deployed", "-o", "jsonpath={.items[0].metadata.labels.version}")


@contextmanager
def catalog_scaled_to(replicas: int) -> Generator[list[str]]:
    """The catalog at ``replicas`` for the block, every pod Ready, and its replica count put back as it was afterwards.

    Where the catalog's autoscaler owns the count, its floor and ceiling are both pinned to ``replicas`` and put back,
    since it would undo a scale of the Deployment within its next pass. The owner allowed this one change to the live
    estate for the load run (XC-244, 2026-12-19); the next reconcile of the release would put it back too, since the chart
    declares it.
    """
    deployment = f"deployment/{CATALOG}"
    autoscaler = f"horizontalpodautoscaler/{CATALOG}"
    scaled_by = kubectl("get", autoscaler, "--ignore-not-found", "-o", "jsonpath={.spec.minReplicas} {.spec.maxReplicas}").split()
    before = kubectl("get", deployment, "-o", "jsonpath={.spec.replicas}")

    def bounded(floor: int | str, ceiling: int | str) -> None:
        kubectl("patch", autoscaler, "--type=merge", "-p", json.dumps({"spec": {"minReplicas": int(floor), "maxReplicas": int(ceiling)}}))

    try:
        if scaled_by:
            bounded(replicas, replicas)
        else:
            kubectl("scale", deployment, f"--replicas={replicas}")
        # The autoscaler applies its new bounds on its next pass, after `rollout status` may already have returned, and a
        # pod the last scale-down is still ending is listed until it has gone: wait for exactly `replicas`, each Ready.
        deadline = time.monotonic() + 300
        while True:
            pods = catalog_pods()
            ready = kubectl("get", deployment, "-o", "jsonpath={.status.readyReplicas}")
            if len(pods) == replicas and ready == str(replicas):
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"{deployment} runs {len(pods)} pods, {ready or 0} Ready, not the {replicas} it was scaled to: {pods}")
            time.sleep(2)
        yield pods
    finally:
        if scaled_by:
            bounded(*scaled_by)
        else:
            kubectl("scale", deployment, f"--replicas={before}")
        kubectl("rollout", "status", deployment, "--timeout=300s")


def cpu_usage_usec(pod: str, container: str = "catalog") -> int | None:
    """The cgroup's cumulative CPU time of ``pod``'s container, in microseconds (`cpu.stat`'s `usage_usec`); ``None`` for a
    pod kubectl could not exec into, which a pod that ended answers (exit 1).

    Raises:
        ValueError: `cpu.stat` names no `usage_usec`.
    """
    out = kubectl("exec", pod, "-c", container, "--", "cat", "/sys/fs/cgroup/cpu.stat", answers=frozenset({0, 1}))
    if not out:
        return None
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key == "usage_usec":
            return int(value)
    raise ValueError(f"{pod}: cpu.stat names no usage_usec")


class CpuWindow:
    """Each catalog pod's CPU between :meth:`start` and :meth:`stop`."""

    def __init__(self, pods: Sequence[str]) -> None:
        self.pods = list(pods)
        self._began: dict[str, tuple[float, int | None]] = {}

    def start(self) -> None:
        self._began = {pod: (time.monotonic(), cpu_usage_usec(pod)) for pod in self.pods}

    def stop(self) -> list[PodCpu]:
        """Each pod's cores over the window; a pod that ended inside it is reported with none, and the leg's restart
        reading names it."""
        read: list[PodCpu] = []
        for pod, (at, used) in self._began.items():
            now = cpu_usage_usec(pod)
            cores = None if now is None or used is None else (now - used) / 1e6 / (time.monotonic() - at)
            read.append(PodCpu(pod=pod, cores=cores))
        return read


class Telemetry(BaseModel):
    """The catalog's own instruments over the drive's window, read from the telemetry store."""

    pool_wait_p99_seconds: float | None = None
    pool_timeouts: float | None = None
    pool_used_max: float | None = None
    relay_owed_max: float | None = None
    relay_oldest_age_max_seconds: float | None = None
    writes_shed: float | None = None
    feed_shed: float | None = None
    #: Each reading the store did not answer, and why: never guessed.
    unread: list[str] = Field(default_factory=list)


#: Each telemetry reading as a PromQL query over the drive's window (`{w}` is the window, as `600s`).
QUERIES: dict[str, str] = {
    "pool_wait_p99_seconds": 'histogram_quantile(0.99, sum by (le) (increase(db_client_connection_wait_time_seconds_bucket{{service_name="catalog"}}[{w}])))',
    "pool_timeouts": 'sum(increase(db_client_connection_timeouts_total{{service_name="catalog"}}[{w}]))',
    "pool_used_max": 'max(max_over_time(db_client_connection_count{{service_name="catalog", db_client_connection_state="used"}}[{w}]))',
    "relay_owed_max": "max(max_over_time(catalog_events_owed_owed[{w}]))",
    "relay_oldest_age_max_seconds": "max(max_over_time(catalog_events_owed_oldest_age_seconds[{w}]))",
    "writes_shed": "sum(increase(catalog_writes_shed_total[{w}]))",
    "feed_shed": "sum(increase(catalog_commit_feed_shed_total[{w}]))",
}

type PromQuery = Callable[[str, str, float], list[dict[str, Any]]]


def telemetry(greptime: str, *, ended: datetime, seconds: float, query: PromQuery | None = None) -> Telemetry:
    """The catalog's instruments over the ``seconds`` before ``ended``."""
    ask = query or _promql
    window = f"{max(60, round(seconds))}s"
    read: dict[str, float] = {}
    unread: list[str] = []
    for name, template in QUERIES.items():
        try:
            series = ask(greptime, template.format(w=window), ended.timestamp())
        except requests.RequestException as failed:
            unread.append(f"{name}: {type(failed).__name__}")
            continue
        values = [float(s["value"][1]) for s in series if s.get("value")]
        values = [v for v in values if v == v]  # a quantile over an empty histogram answers NaN
        if values:
            read[name] = max(values)
        else:
            unread.append(f"{name}: no series")
    return Telemetry.model_validate({**read, "unread": unread})


def _promql(greptime: str, query: str, at: float) -> list[dict[str, Any]]:
    answer = requests.get(f"{greptime}/v1/prometheus/api/v1/query", params={"query": query, "time": at}, timeout=30)
    answer.raise_for_status()
    return answer.json()["data"]["result"]


def report(title: str, done: Drive, cpu: Sequence[PodCpu], read: Telemetry, *, revision: str) -> str:
    """The drive's numbers as the Markdown section `docs/load/` keeps."""
    lines = [
        f"## {title}",
        "",
        f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC, helm revision {revision}: {done.workers} workers for {done.seconds:.0f} s, "
        f"{len(done.samples)} requests, {len(done.commits)} appends and {len(done.created)} creates answered 200, "
        f"{len(done.abandoned)} appends Lance gave up on.",
        "",
        "| door | requests | per s | p50 ms | p95 ms | p99 ms | statuses | codes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for door, s in stats(done.samples, done.seconds).items():
        lines.append(
            f"| {door} | {s.requests} | {s.per_second:.1f} | {s.p50_ms:.0f} | {s.p95_ms:.0f} | {s.p99_ms:.0f} | {json.dumps(s.statuses)} | {json.dumps(s.codes)} |"
        )
    lines += ["", "| catalog pod | CPU cores |", "|---|---|", *(f"| {c.pod} | {'gone' if c.cores is None else f'{c.cores:.2f}'} |" for c in cpu), ""]
    lines += ["| catalog telemetry | value |", "|---|---|", *(f"| {name} | {value} |" for name, value in read.model_dump(exclude={"unread"}).items())]
    if read.unread:
        lines += ["", f"Not read: {', '.join(read.unread)}."]
    return "\n".join(lines) + "\n"
