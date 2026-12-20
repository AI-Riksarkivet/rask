"""What every load leg seeds and reads back to judge that the lakehouse lost or doubled nothing under it (XC-244).

A leg drives stock clients through the edge (`load_drive`), then hands what its drive was answered to :func:`judged`,
which reads the estate after the drive and names every property that did not hold, so one failed property never hides
whether the others held:

- no answer but 200, or a refusal of load (`load_drive.unexpected`);
- no catalog pod restarted;
- a create that was refused left no table;
- every table holds exactly the rows its creates and its appends answered 200 for, so no refused or abandoned append
  landed and none landed twice;
- every append answered 200 is on the commit feed, and a table an append was given up on shows no version no append was
  answered for;
- the catalog's provenance of every answered version names its run and its one input.
"""

import os
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import commit_feed
from byo_scenario import CATALOG, Identity, NamedRun, ok
from commit_feed import Cursor, lance_facet
from load_drive import ROWS_PER_WRITE, Drive, percentile, rows, stats, unexpected
from pydantic import BaseModel, Field

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: The Gateway every leg drives through, as every client reaches the catalog.
EDGE = os.environ.get("RASK_E2E_EDGE_URL", "").rstrip("/")
GREPTIME = os.environ.get("LANCE_E2E_GREPTIME_URL", "").rstrip("/")
#: The file each leg's numbers are appended to, for `docs/load/`.
REPORT = os.environ.get("RASK_LOAD_REPORT")
#: Each door's p99 ceiling, in milliseconds, under the mixed workload of 16 workers at the catalog's autoscaler floor or
#: one replica: about one and a half times the worse p99 of the first run's two legs (helm revision 277, 2026-12-19,
#: `docs/load/2026-12-19-mixed.md`), so a regression past that fails the leg while the run-to-run spread does not. The
#: append's is held under Lance's 30 s commit-retry budget, which bounds a contended append's own wait. The warehouse
#: listing, first driven by the size leg, takes the read doors' ceiling.
CEILINGS_MS: dict[str, float] = {
    "append": 25_000,
    "create": 7_500,
    "describe": 4_000,
    "downstream": 4_000,
    "feed": 4_000,
    "list": 4_000,
    "upstream": 4_000,
    "vend": 4_000,
    "warehouses": 4_000,
}


def seeded(admin: Identity, job: Identity, namespace: str, count: int) -> list[str]:
    """``count`` tables in a new ``namespace``, each created by ``job`` with one write's rows at version 1."""
    ok(admin.http.post(f"{CATALOG}/v1/namespace/{namespace}/create", json={}, timeout=60))
    made: list[str] = []
    for index in range(count):
        table = f"{namespace}$s{index:03d}"
        ok(
            job.http.post(
                f"{CATALOG}/v1/table/{quote(table, safe='')}/create",
                data=encode_arrow_stream(rows()),
                headers={"content-type": ARROW_STREAM_MEDIA_TYPE, **NamedRun(job="load-seed").context()},
                timeout=60,
            )
        )
        made.append(table)
    return made


def noted(text: str) -> None:
    """Print a leg's numbers, and append them to :data:`REPORT` when it names a file."""
    print(text)  # noqa: T201 — the run's numbers, read by whoever runs it
    if REPORT:
        with open(REPORT, "a", encoding="utf-8") as out:
            out.write(text + "\n")


def recorded(title: str, done: Drive, text: str) -> None:
    """:func:`noted`, for a drive that must have sent something."""
    noted(text)
    assert done.samples, f"{title}: the drive sent nothing"


def judged(job: Identity, done: Drive, tables: Sequence[str], *, since: Cursor, restarted: tuple[dict[str, int], dict[str, int]]) -> list[str]:
    """Every property of the module docstring that did not hold after ``done``, read as ``job``.

    ``tables`` are every table the leg started with; the tables its drive created are read too. ``since`` is the commit
    feed's head before the drive, and ``restarted`` each catalog pod's restarts before and after it.
    """
    broken: list[str] = []
    if wrong := unexpected(done.samples):
        broken.append(
            f"{len(wrong)} answers were neither 200 nor a refusal of load: {Counter((s.door, s.status, (s.detail or '')[:160]) for s in wrong).most_common(10)}"
        )
    before, after = restarted
    if after != before:
        broken.append(f"a catalog pod restarted under load: {before} -> {after}")
    if left := [table for table in done.refused_creates if _exists(job, table)]:
        broken.append(f"refused creates left tables: {left}")
    # A create whose answer was lost may have landed; no append was sent to it, so it holds its own rows or is absent.
    if partial := {t: n for t in done.unanswered_creates if _exists(job, t) and (n := _rows_in(job, t)) != ROWS_PER_WRITE}:
        broken.append(f"creates whose answer was lost hold other rows than their own: {partial}")

    appended: dict[str, list[int]] = defaultdict(list)
    for commit in done.commits:
        appended[commit.table].append(commit.version)
    if doubled := {t: sorted(v) for t, v in appended.items() if len(v) != len(set(v))}:
        broken.append(f"two appends were answered the same version of one table: {doubled}")
    created = {create.table for create in done.created}
    everything = [*dict.fromkeys([*tables, *(create.table for create in done.created)])]
    with ThreadPoolExecutor(max_workers=8) as pool:
        held = dict(zip(everything, pool.map(lambda table: _rows_in(job, table), everything), strict=True))
    if miscounted := {t: (n, ROWS_PER_WRITE * (1 + len(appended[t]))) for t, n in held.items() if n != ROWS_PER_WRITE * (1 + len(appended[t]))}:
        broken.append(f"tables holding other rows than their answered writes (held, answered): {miscounted}")

    # An append Lance gave up on landed nothing: its rows are held to the count above, and its table's feed to showing no
    # version but its create's (1) and the appends answered for it, so no unanswered version is there to record.
    unfed: dict[str, list[int]] = {}
    unanswered: dict[str, list[int]] = {}
    for table in {*appended, *done.abandoned, *created}:
        fed = {int(lance_facet(row)["version"]) for row in commit_feed.read_forward(job, since=since, table=table) if "version" in lance_facet(row)}
        if missing := sorted({*appended[table], *({1} if table in created else set())} - fed):
            unfed[table] = missing
        if table in done.abandoned and (extra := sorted(fed - {1, *appended[table]})):
            unanswered[table] = extra
    if unfed:
        broken.append(f"creates and appends answered 200 that the commit feed does not show: {unfed}")
    if unanswered:
        broken.append(f"tables an append was given up on show versions no append was answered for: {unanswered}")

    answered = [*done.created, *done.commits]
    with ThreadPoolExecutor(max_workers=8) as pool:
        named = list(pool.map(lambda commit: _provenance(job, commit.table, commit.version), answered))
    if unrecorded := [(c.table, c.version, got) for c, got in zip(answered, named, strict=True) if got != (c.run_id, c.inputs)]:
        broken.append(f"{len(unrecorded)} writes whose provenance does not name their run and its inputs: {unrecorded[:10]}")
    return broken


def over_ceilings(done: Drive) -> list[str]:
    """Each door whose p99 over ``done`` passed its :data:`CEILINGS_MS`; a door with no ceiling is named too, so a new door
    in the mix gets one."""
    measured = stats(done.samples, done.seconds)
    return [
        f"{door}: p99 {s.p99_ms:.0f} ms over its ceiling of {CEILINGS_MS[door]:.0f} ms" if door in CEILINGS_MS else f"{door}: no p99 ceiling stated"
        for door, s in measured.items()
        if door not in CEILINGS_MS or s.p99_ms > CEILINGS_MS[door]
    ]


class TimedRead(BaseModel):
    """One read door asked :data:`TIMED_CALLS` times in a row on a quiet estate, and its bound."""

    door: str
    path: str
    params: dict[str, str | int] = Field(default_factory=dict)
    bound_ms: float


#: How many times each read of :func:`timed_reads` is asked: enough for a p95, few enough to stay quiet.
TIMED_CALLS = 20


def timed_reads(caller: Identity, reads: Sequence[TimedRead]) -> tuple[str, list[str]]:
    """Ask each read :data:`TIMED_CALLS` times as ``caller``, one at a time; the Markdown table of their times, and each
    read whose p95 passed its bound or that answered other than 200."""
    lines = ["| read | calls | p50 ms | p95 ms | max ms | bound ms | statuses |", "|---|---|---|---|---|---|---|"]
    broken: list[str] = []
    for read in reads:
        seconds: list[float] = []
        statuses: Counter[int] = Counter()
        for _ in range(TIMED_CALLS):
            began = time.monotonic()
            answer = caller.http.get(f"{CATALOG}{read.path}", params=read.params, timeout=60)
            seconds.append((time.monotonic() - began) * 1000)
            statuses[answer.status_code] += 1
        ordered = sorted(seconds)
        p95 = percentile(ordered, 0.95)
        lines.append(
            f"| {read.door} | {TIMED_CALLS} | {percentile(ordered, 0.50):.0f} | {p95:.0f} | {ordered[-1]:.0f} | {read.bound_ms:.0f} | {dict(statuses)} |"
        )
        if set(statuses) != {200}:
            broken.append(f"{read.door} answered {dict(statuses)}")
        if p95 > read.bound_ms:
            broken.append(f"{read.door}: p95 {p95:.0f} ms over its bound of {read.bound_ms:.0f} ms")
    return "\n".join(lines) + "\n", broken


def _rows_in(job: Identity, table: str) -> int:
    counted = job.http.post(f"{CATALOG}/v1/table/{quote(table, safe='')}/count_rows", json={}, timeout=60)
    assert counted.status_code == 200, f"{table}: count_rows -> {counted.status_code}: {counted.text[:300]}"
    return int(counted.text)


def _exists(job: Identity, table: str) -> bool:
    answer = job.http.post(f"{CATALOG}/v1/table/{quote(table, safe='')}/exists", json={}, timeout=60)
    assert answer.status_code in (200, 404), f"{table}: exists -> {answer.status_code}: {answer.text[:300]}"
    return answer.status_code == 200


def _provenance(job: Identity, table: str, version: int) -> tuple[str | None, int]:
    """The run the catalog's provenance of ``version`` of ``table`` names, and how many inputs it holds."""
    answer = job.http.get(f"{CATALOG}/management/v1/table/{quote(table, safe='')}/provenance", params={"version": version}, timeout=60)
    if answer.status_code == 404:
        return None, 0
    commit = ok(answer)
    return commit.get("run_id"), len(commit["inputs"])
