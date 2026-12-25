"""Many clients calling the catalog at once, and what each request was answered.

The catalog's address must be the cluster's Gateway. The catalog's Service sends every request from one host to one
replica, and the others would stand idle.
"""

import json
import random
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import lance
import lance_namespace
import pyarrow as pa
import requests
from byo_scenario import CLOSE_EACH_REQUEST, NamedRun
from chaos import CATALOG, CATALOG_ROWS, RELEASE, kubectl
from pydantic import BaseModel, Field

from lakehouse.arrow_ipc import encode_arrow_stream


#: Rows per create and per append: few, so that the time measured is the catalog's.
ROWS_PER_WRITE = 100
#: The status of a sample that has no HTTP status: pylance raised, or no answer arrived.
STOCK_CLIENT_FAILED = 0
#: What pylance raises when Lance's commit retries run out. Lance checks its deadline before each commit and never cancels
#: one under way (pylance 15.0.0), so such an append committed nothing.
GAVE_UP = "Too many concurrent writers"
#: Each door's weight in the mixed workload.
MIX: dict[str, int] = {"describe": 20, "list": 10, "vend": 15, "feed": 10, "upstream": 5, "downstream": 5, "append": 25, "create": 10}


class Sample(BaseModel):
    """What one request was answered.

    A stock append is several requests inside pylance, and counts as one.
    """

    door: str
    #: Seconds since the drive started.
    started: float
    seconds: float
    status: int
    #: The error body's `code`.
    code: int | None = None
    retry_after: bool = False
    table: str | None = None
    #: The start of what a failed request said.
    detail: str | None = None
    #: Whether pylance raised `GAVE_UP`.
    gave_up: bool = False


class Commit(BaseModel):
    """One write that was answered 200: the version it committed, its run, and how many inputs the run named."""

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
    #: The creates answered 200.
    created: list[Commit]
    #: Tables whose create was refused. None may exist afterwards.
    refused_creates: list[str]
    #: Tables whose create got no answer. Each may exist, with the create's rows and no more.
    unanswered_creates: list[str]
    #: The table of each append that raised `GAVE_UP`. None may hold a version that no answer named.
    abandoned: list[str]


def percentile(ordered: Sequence[float], q: float) -> float:
    """The `q` quantile (0 to 1) of the ascending `ordered` by the nearest-rank method; 0 for no values."""
    if not ordered:
        return 0.0
    rank = max(1, -(-round(q * 1000) * len(ordered) // 1000))
    return ordered[min(rank, len(ordered)) - 1]


def stats(samples: Iterable[Sample], seconds: float) -> dict[str, DoorStats]:
    """Each door's numbers over `samples`, taken in a drive of `seconds`."""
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
    """One worker's client of the catalog, with one person's bearer."""

    def __init__(self, catalog: str, bearer: str, principal: str) -> None:
        self.catalog = catalog
        self.bearer = bearer
        self.principal = principal
        self.http = requests.Session()
        self.http.headers["authorization"] = f"Bearer {bearer}"
        self.http.headers["connection"] = CLOSE_EACH_REQUEST

    def stock(self) -> lance_namespace.LanceNamespace:
        """A stock namespace client with the same bearer."""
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
    """The mixed workload over one namespace's tables, and what it committed.

    Each table given must hold `ROWS_PER_WRITE` rows at version 1. An append names the first of them as its run's input.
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
        """Send one request to `door` about a table that `chosen` picks.

        A request whose answer never arrived is a sample with the status `STOCK_CLIENT_FAILED`.
        """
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
    """Run `workload` for `seconds` with one thread per client, each choosing its next door by the mix's weights."""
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

    # A workload may be driven more than once, and each drive reports only what it did itself.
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
    """Several drives of one workload, one after another, as a single drive."""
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
    """The samples that failed for another reason than load.

    Under load the catalog may answer 429 or 503 with `Retry-After`, and Lance may give up on an append.
    """
    return [s for s in samples if s.status != 200 and not s.gave_up and not (s.status in (429, 503) and s.retry_after)]


class PodCpu(BaseModel):
    """One pod's CPU over a window; `None` when it could not be read at the start or the end."""

    pod: str
    cores: float | None


def catalog_pods() -> list[str]:
    """The names of the release's catalog pods and rows pods."""
    selector = f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/component in (catalog,catalog-rows)"
    return kubectl("get", "pods", "-l", selector, "-o", "jsonpath={.items[*].metadata.name}").split()


#: The restart count given for a pod that no longer exists, so that a pod replaced under load shows as a change.
GONE = -1


def restarts(pods: Iterable[str]) -> dict[str, int]:
    """How often each pod's containers have restarted, or `GONE`."""
    counted: dict[str, int] = {}
    for pod in pods:
        name, *restarted = kubectl(
            "get", "pod", pod, "--ignore-not-found", "-o", "jsonpath={.metadata.name} {.status.containerStatuses[*].restartCount}"
        ).split() or [""]
        counted[pod] = sum(int(n) for n in restarted) if name else GONE
    return counted


def helm_revision() -> str:
    """The release's deployed Helm revision."""
    return kubectl("get", "secret", "-l", f"owner=helm,name={RELEASE},status=deployed", "-o", "jsonpath={.items[0].metadata.labels.version}")


@contextmanager
def catalog_scaled_to(replicas: int) -> Generator[list[str]]:
    """Run the catalog and its rows Deployment at `replicas` ready pods each for the block, and put the counts back after.

    An autoscaler would undo a scale of its Deployment, so where there is one its bounds are changed and put back.
    """
    with ExitStack() as stack:
        for name in (CATALOG, CATALOG_ROWS):
            stack.enter_context(_scaled_to(name, replicas))
        # `rollout status` would not do: the autoscaler acts on its new bounds only at its next pass, and a pod that is
        # still ending is listed until it has gone.
        deadline = time.monotonic() + 300
        while True:
            pods = catalog_pods()
            ready = [kubectl("get", f"deployment/{name}", "-o", "jsonpath={.status.readyReplicas}") for name in (CATALOG, CATALOG_ROWS)]
            if len(pods) == 2 * replicas and ready == [str(replicas)] * 2:
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"the catalog and its rows pods are {pods}, {ready} Ready, not the {replicas} each was scaled to")
            time.sleep(2)
        yield pods


@contextmanager
def _scaled_to(name: str, replicas: int) -> Generator[None]:
    """Ask for `replicas` pods of the Deployment `name`, and put its count back once the block ends."""
    deployment, autoscaler = f"deployment/{name}", f"horizontalpodautoscaler/{name}"
    scaled_by = kubectl("get", autoscaler, "--ignore-not-found", "-o", "jsonpath={.spec.minReplicas} {.spec.maxReplicas}").split()
    before = kubectl("get", deployment, "-o", "jsonpath={.spec.replicas}")

    def bounded(floor: int | str, ceiling: int | str) -> None:
        kubectl("patch", autoscaler, "--type=merge", "-p", json.dumps({"spec": {"minReplicas": int(floor), "maxReplicas": int(ceiling)}}))

    try:
        if scaled_by:
            bounded(replicas, replicas)
        else:
            kubectl("scale", deployment, f"--replicas={replicas}")
        yield
    finally:
        if scaled_by:
            bounded(*scaled_by)
        else:
            kubectl("scale", deployment, f"--replicas={before}")
        kubectl("rollout", "status", deployment, "--timeout=300s")


def cpu_usage_usec(pod: str, container: str = "catalog") -> int | None:
    """The CPU time the container has used since it started, in microseconds; `None` for a pod that has ended.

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
    """Each catalog pod's CPU between `start` and `stop`."""

    def __init__(self, pods: Sequence[str]) -> None:
        self.pods = list(pods)
        self._began: dict[str, tuple[float, int | None]] = {}

    def start(self) -> None:
        self._began = {pod: (time.monotonic(), cpu_usage_usec(pod)) for pod in self.pods}

    def stop(self) -> list[PodCpu]:
        """Each pod's cores over the window."""
        read: list[PodCpu] = []
        for pod, (at, used) in self._began.items():
            now = cpu_usage_usec(pod)
            cores = None if now is None or used is None else (now - used) / 1e6 / (time.monotonic() - at)
            read.append(PodCpu(pod=pod, cores=cores))
        return read


class Telemetry(BaseModel):
    """The catalog's own metrics over a drive, read from the telemetry store."""

    pool_wait_p99_seconds: float | None = None
    pool_timeouts: float | None = None
    pool_used_max: float | None = None
    relay_owed_max: float | None = None
    relay_oldest_age_max_seconds: float | None = None
    writes_shed: float | None = None
    feed_shed: float | None = None
    #: Each metric the store did not answer, and why.
    unread: list[str] = Field(default_factory=list)


#: The PromQL query for each field of `Telemetry`, where `{w}` is the window, such as `600s`.
QUERIES: dict[str, str] = {
    "pool_wait_p99_seconds": 'histogram_quantile(0.99, sum by (le) (increase(db_client_connection_wait_time_seconds_bucket{{service_name=~"catalog|catalog-rows"}}[{w}])))',
    "pool_timeouts": 'sum(increase(db_client_connection_timeouts_total{{service_name=~"catalog|catalog-rows"}}[{w}]))',
    "pool_used_max": 'max(max_over_time(db_client_connection_count{{service_name=~"catalog|catalog-rows",db_client_connection_state="used"}}[{w}]))',
    "relay_owed_max": "max(max_over_time(catalog_events_owed_owed[{w}]))",
    "relay_oldest_age_max_seconds": "max(max_over_time(catalog_events_owed_oldest_age_seconds[{w}]))",
    "writes_shed": "sum(increase(catalog_writes_shed_total[{w}]))",
    "feed_shed": "sum(increase(catalog_commit_feed_shed_total[{w}]))",
}

type PromQuery = Callable[[str, str, float], list[dict[str, Any]]]


def telemetry(greptime: str, *, ended: datetime, seconds: float, query: PromQuery | None = None) -> Telemetry:
    """The catalog's metrics over the `seconds` before `ended`, or over 60 seconds if that is longer."""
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
    """The drive's numbers as a Markdown section for `docs/load/`."""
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
