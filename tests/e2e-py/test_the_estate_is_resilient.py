"""Each test takes one dependency of a deployed release down, writes while it is gone, and brings it back.

Answering again is not enough. A test ends by checking that Lance holds just the commits the pipeline was told landed,
and that the catalog's provenance matches them. The tests run only with `--chaos`, since they stop the release's services.
"""

import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Literal

import bus
import byo_scenario as scenario
import chaos
import lance
import lance_namespace as ln
import pytest
import requests
from byo_scenario import CATALOG, Commit, NamedRun, Tenant
from chaos import Workload
from correctness import as_named, edges_named, history_of, rask_properties, recorded_edges
from pydantic import BaseModel
from refusals import body_of, problem_code

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.fga_ids import user_object
from maintenance.services.queue_wire import ARRIVALS_CONSUMER, ARRIVALS_STREAM


#: The Lance Namespace error code for a service that cannot answer now.
SERVICE_UNAVAILABLE = 17
#: How long the estate may take to be correct again. The catalog sends the announcements it still owes every 60 s.
RECOVERY_SECONDS = chaos.SETTLE_SECONDS
#: How long the bus stays down. A NATS client that is still reconnecting when the bus returns resumes its subscriptions, so
#: only an outage longer than its reconnect window makes a service open a new connection.
BUS_OUTAGE_SECONDS = max(float(os.environ.get("LANCE_E2E_BUS_OUTAGE_SECONDS", "0")), chaos.RECONNECT_WINDOW_SECONDS + 30.0)
#: What pylance says of a commit whose answer it lost. The commit may have landed.
COMMIT_RESULT_UNKNOWN = "the commit may or may not have been applied"
#: What pylance says of a request nothing answered. It committed nothing.
NO_DOOR = "Failed to execute request"
#: What pylance says of a commit Lance gave up on after its retries against other writers. It committed nothing.
CONTENDED = "Too many concurrent writers"
#: How many times the catalog may be killed before one kill meets a commit under way. A kill can fall between two.
KILLS = 3

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.chaos,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


class Refusal(BaseModel):
    """A request that was not served: its answer's HTTP status and error code, or neither when no answer came."""

    status: int | None
    code: int | None
    text: str


class Drills:
    """The module's own namespace in the shared tenant, and what the pipeline did there.

    `commits` holds every commit the pipeline was told landed, and `unanswered` every run whose write got no answer.
    """

    def __init__(self, tenant: Tenant) -> None:
        self.tenant = tenant
        self.pipeline = tenant.pipeline
        self.namespace = f"{tenant.project}$c5-{uuid.uuid4().hex[:8]}"
        self.source = [*self.namespace.split("$"), "src"]
        self.commits: list[Commit] = []
        self.unanswered: list[NamedRun] = []
        self._lock = threading.Lock()

    def build(self) -> None:
        """Make the namespace and the source table that every later run names as its input."""
        admin = self.tenant.admin
        scenario.ok(admin.http.post(f"{CATALOG}/v1/namespace/{self.namespace}/create", json={}, timeout=60))
        self.grant(self.pipeline.principal, "writer")
        self._commit(self.source, range(4), NamedRun(job="c5-source"), mode="create")

    def grant(self, principal: str, relation: str) -> None:
        """Grant `relation` on the namespace as the tenant's admin. The catalog announces it on the bus."""
        grant = {"user": principal, "relation": relation}
        scenario.ok(self.tenant.admin.http.post(f"{CATALOG}/management/v1/namespace/{self.namespace}/access/grant", json=grant, timeout=60))

    def run(self, table: list[str]) -> NamedRun:
        """A new run of the pipeline's job for `table`, which read the source table at version 1."""
        return NamedRun(job=f"c5-{table[-1]}", inputs=[{"table": self.source, "version": 1}])

    def make(self, name: str) -> list[str]:
        """Create a table in the namespace with a stock client."""
        table = [*self.namespace.split("$"), name]
        self._commit(table, range(4), self.run(table), mode="create")
        return table

    def append(self, table: list[str], ids: range) -> Commit:
        """Append with a stock client, which writes the files itself and commits through the catalog."""
        return self._commit(table, ids, self.run(table), mode="append")

    def try_append(self, table: list[str], ids: range) -> Commit | None:
        """Append with a stock client; `None` when it fails as an outage makes it fail. Any other failure raises.

        A run whose answer was lost is kept as unanswered, since its commit may have landed.
        """
        run = self.run(table)
        try:
            return self._commit(table, ids, run, mode="append")
        except (ln.LanceNamespaceError, OSError) as error:
            failure = _outage_failure(error)
            if failure is None:
                raise
            if failure == "lost":
                with self._lock:
                    self.unanswered.append(run)
            return None

    def insert(self, table: list[str], ids: range, *, within: float, at: str = CATALOG) -> Commit | Refusal:
        """Insert through the catalog's own door at the address `at`, waiting `within` seconds for an answer.

        A run that got no answer in time is kept as unanswered, since the catalog may still commit it.
        """
        run = self.run(table)
        try:
            answer = self.pipeline.http.post(
                f"{at}/v1/table/{'$'.join(table)}/insert",
                params={"mode": "append"},
                data=encode_arrow_stream(scenario.rows_of(ids)),
                headers={"content-type": ARROW_STREAM_MEDIA_TYPE, **run.context()},
                timeout=within,
            )
        except requests.Timeout:
            with self._lock:
                self.unanswered.append(run)
            return Refusal(status=None, code=None, text=f"no answer within {within:.0f} s")
        except requests.ConnectionError as error:
            return Refusal(status=None, code=None, text=f"no door reached: {str(error)[:200]}")
        if answer.status_code != 200:
            return Refusal(status=answer.status_code, code=problem_code(body_of(answer)), text=f"{answer.status_code}: {answer.text[:300]}")
        return self._record(table, int(answer.json()["version"]), run, operation="insert")

    def describe(self, table: list[str]) -> int | Refusal:
        """The version at which the catalog describes `table` to the pipeline, or the refusal.

        The catalog gives a version only when detailed metadata is asked for.
        """
        try:
            described = self.pipeline.namespace().describe_table(ln.DescribeTableRequest(id=table, vend_credentials=False, load_detailed_metadata=True))
        except ln.LanceNamespaceError as error:
            return Refusal(status=None, code=error.code, text=str(error)[:300])
        assert described.version is not None, f"{table} described no version"
        return int(described.version)

    def describe_at_the_door(self, table: list[str]) -> int | Refusal:
        """The same as `describe`, over plain HTTP.

        The namespace client also reports code 17 for a host it cannot reach, which here must not pass for the catalog's
        own refusal.
        """
        try:
            answer = self.pipeline.http.post(
                f"{CATALOG}/v1/table/{'$'.join(table)}/describe", json={"vend_credentials": False, "load_detailed_metadata": True}, timeout=60
            )
        except requests.ConnectionError as error:
            return Refusal(status=None, code=None, text=f"no door reached: {str(error)[:200]}")
        if answer.status_code != 200:
            return Refusal(status=answer.status_code, code=problem_code(body_of(answer)), text=f"{answer.status_code}: {answer.text[:300]}")
        return int(answer.json()["version"])

    def serving(self, table: list[str]) -> None:
        """Wait until the catalog has stayed ready for a whole readiness probe and describes `table` again.

        One answered request is not enough: a replica that failed its probes during the outage can still be taken out of
        service after it answers.
        """
        steady = chaos.readiness_period(chaos.CATALOG) + 2.0
        chaos.held(chaos.catalog_in_rotation, "the catalog did not stay in rotation", steady=steady, within=RECOVERY_SECONDS)
        chaos.until(lambda: isinstance(self.describe(table), int), f"the catalog did not describe {table} again", within=RECOVERY_SECONDS)

    def _commit(self, table: list[str], ids: range, run: NamedRun, *, mode: Literal["create", "append"]) -> Commit:
        stamped = run.transaction_properties(author=self.pipeline.principal)
        client = self.pipeline.namespace()
        if mode == "create":
            written = lance.write_dataset(
                scenario.rows_of(ids),
                namespace_client=client,
                table_id=table,
                mode="create",
                data_storage_version="2.2",
                enable_stable_row_ids=True,
                transaction_properties=stamped,
            )
        else:
            written = lance.write_dataset(scenario.rows_of(ids), namespace_client=client, table_id=table, mode="append", transaction_properties=stamped)
        return self._record(table, written.version, run)

    def _record(self, table: list[str], version: int, run: NamedRun, *, operation: str | None = None) -> Commit:
        """Keep a commit the pipeline was told landed.

        `operation` is what the catalog's door stamps on a commit it makes, and `None` for a stock client's.
        """
        commit = Commit(table="$".join(table), version=version, run=run, operation=operation)
        with self._lock:
            self.commits.append(commit)
        return commit

    def granted_in_the_control_feed(self, principal: str, relation: str) -> bool:
        """Whether the catalog's control feed, which it fills from the bus, shows this grant on the namespace."""
        try:
            answer = self.tenant.admin.http.get(f"{CATALOG}/management/v1/events", params={"since": 0}, timeout=30)
        except requests.ConnectionError:
            return False
        if answer.status_code == 503:
            # The catalog's own connection returns a little after the bus does, and until then the feed answers 503.
            return False
        events = scenario.ok(answer)["events"]
        return any(
            event.get("action") == "grant_added"
            and event.get("object_name") == self.namespace
            and (event.get("extra") or {}).get("subject") == user_object(principal)
            and (event.get("extra") or {}).get("relation") == relation
            for event in events
        )

    def assert_correct(self, tables: Iterable[list[str]]) -> None:
        """Check Lance's history of `tables` and the catalog's provenance against what the pipeline did.

        A commit whose answer was lost may have landed, at most once. It may lack its provenance, since a catalog killed
        right after the commit had not yet recorded that it owes an announcement.
        """
        names = ["$".join(table) for table in tables]
        author = self.pipeline.principal
        history = history_of(self.pipeline, names)
        acknowledged = as_named((commit for commit in self.commits if commit.table in names), author=author)
        lost = {run.run_id: rask_properties(run.transaction_properties(author=author)) for run in self.unanswered}
        landed = {key: properties for key, properties in history.items() if key not in acknowledged and properties.get("rask.run_id") in lost}
        runs = Counter(properties.get("rask.run_id") for properties in history.values())
        owed = edges_named({key: history[key] for key in acknowledged if key in history})
        edges = recorded_edges(self.tenant.admin, history, expected=owed, within=RECOVERY_SECONDS)
        unowed = [edge for edge in edges if (edge.out_table, edge.out_branch, edge.out_version) in landed]

        assert history == acknowledged | landed, "Lance holds a version the pipeline did not commit, or lacks one it was told landed"
        assert all(properties == lost[str(properties["rask.run_id"])] for properties in landed.values())
        assert [run for run, count in runs.items() if count > 1] == []
        assert Counter(edge for edge in edges if edge not in unowed) == Counter(owed)
        assert Counter(unowed) <= Counter(edges_named(landed)), f"a commit whose answer was lost has an edge it does not name, or two: {unowed}"


def _outage_failure(error: Exception) -> Literal["lost", "refused"] | None:
    """How an outage made a stock commit fail: its answer was lost, or it committed nothing. `None` for any other failure.

    pylance tells these apart only in the text of its errors.
    """
    text = str(error)
    if COMMIT_RESULT_UNKNOWN in text:
        return "lost"
    if isinstance(error, ln.ServiceUnavailableError) or NO_DOOR in text or CONTENDED in text:
        return "refused"
    return None


def _refused(probe: Commit | Refusal | int) -> bool:
    """Whether the catalog itself answered that it is unavailable. A missing answer does not count."""
    return isinstance(probe, Refusal) and (probe.status, probe.code) == (503, SERVICE_UNAVAILABLE)


@pytest.fixture(scope="module")
def drills(byo_tenant: Tenant) -> Drills:
    made = Drills(byo_tenant)
    made.build()
    return made


def test_an_object_store_outage_refuses_a_write_and_the_estate_recovers_correct(drills: Drills) -> None:
    """The catalog must refuse the write itself, within the time its own store timeouts allow."""
    table = drills.make("store")
    bound = chaos.store_outage_answer_bound()

    with chaos.scaled_to_zero(Workload(kind="statefulset", name=chaos.STORE)):
        refused = drills.insert(table, range(4, 8), within=bound)
    chaos.until(chaos.store_answers, "the object store did not answer again", within=RECOVERY_SECONDS)
    drills.serving(table)
    drills.append(table, range(8, 12))

    assert _refused(refused), f"a write while the object store was gone answered {refused}"
    drills.assert_correct([table])


def test_an_authorization_outage_refuses_a_governed_write_and_the_estate_recovers_correct(drills: Drills) -> None:
    """The catalog must answer that it is unavailable. A 403 would tell the caller that a grant is missing."""
    table = drills.make("authz")

    with chaos.scaled_to_zero(Workload(kind="deployment", name=chaos.OPENFGA)):
        refused = drills.insert(table, range(4, 8), within=RECOVERY_SECONDS)
    drills.serving(table)
    drills.append(table, range(8, 12))

    assert _refused(refused), f"a write while OpenFGA was gone answered {refused}"
    drills.assert_correct([table])


def test_a_bus_outage_loses_no_announcement_restarts_no_pod_and_the_estate_recovers_correct(drills: Drills) -> None:
    """Commits and grants made while the bus is gone still land, and are announced once it is back.

    The grant must then reach the catalog's own feed, and maintenance must handle every announcement if the release
    declares its consumer.
    """
    table = drills.make("bus")
    grantee = f"{drills.pipeline.principal.split('~', 1)[0]}~c5-grantee-{uuid.uuid4().hex[:8]}"
    before = chaos.container_restarts(chaos.BUS_CLIENTS)
    commit_lane = bus.declared(ARRIVALS_STREAM, ARRIVALS_CONSUMER)

    with chaos.scaled_to_zero(Workload(kind="statefulset", name=chaos.BUS)):
        down_since = time.monotonic()
        while_gone = [drills.append(table, range(4 * n, 4 * n + 4)) for n in range(1, 3)]
        drills.grant(grantee, "reader")
        time.sleep(max(0.0, BUS_OUTAGE_SECONDS - (time.monotonic() - down_since)))
    chaos.until(chaos.bus_answers, "the bus did not answer again", within=RECOVERY_SECONDS)
    chaos.until(
        lambda: drills.granted_in_the_control_feed(grantee, "reader"),
        "the catalog's control feed did not take the grant made while the bus was gone",
        within=RECOVERY_SECONDS,
    )
    drills.serving(table)
    drills.append(table, range(12, 16))
    if commit_lane:
        bus.wait_until_acked(ARRIVALS_STREAM, (ARRIVALS_CONSUMER,), bus.last_seq(ARRIVALS_STREAM), within=RECOVERY_SECONDS)

    assert [commit.version for commit in while_gone] == [2, 3]
    assert chaos.container_restarts(chaos.BUS_CLIENTS) == before, "a pod of the catalog restarted or was replaced across the bus outage"
    drills.assert_correct([table])


def test_an_issuer_outage_keeps_an_existing_token_while_a_door_holds_its_keys_and_refuses_it_once_the_door_must_fetch_them(drills: Drills) -> None:
    """The catalog keeps the issuer's keys in memory, so a restart makes it fetch them.

    A token it then cannot check is answered as unavailable, since the caller did nothing wrong.
    """
    catalog = Workload(kind="deployment", name=chaos.CATALOG)
    table = drills.make("issuer")
    chaos.restarted(catalog)
    drills.serving(table)

    with chaos.unreachable(chaos.ISSUER):
        held = drills.try_append(table, range(4, 8))
        chaos.restarted(catalog)
        chaos.until(chaos.catalog_answers, "the restarted catalog did not answer", within=RECOVERY_SECONDS)
        fetching = drills.describe_at_the_door(table)
    drills.serving(table)
    drills.append(table, range(8, 12))

    assert isinstance(held, Commit), "an existing token was refused by a door that held the issuer's keys"
    assert _refused(fetching), f"a door that had to fetch the issuer's keys while it was gone answered {fetching}"
    drills.assert_correct([table])


def test_a_sealed_secret_store_is_ridden_through_until_the_catalogs_login_runs_out_and_the_estate_recovers_correct(drills: Drills) -> None:
    """The catalog signs with the key it holds until its login to the secret store has run out.

    From then it cannot sign an announcement, so it refuses every write before committing it.
    """
    table = drills.make("secrets")

    with chaos.sealed_store():
        ridden = drills.insert(table, range(4, 8), within=RECOVERY_SECONDS)
        chaos.until(
            lambda: chaos.catalog_signing() == {False}, "the catalog still held its signing key with its store sealed", within=chaos.signer_drop_seconds()
        )
        # A rows pod commits an insert, and the Services send to no pod that has been without a key for long.
        with chaos.one_pod(chaos.CATALOG_ROWS) as rows_pod:
            refused = drills.insert(table, range(8, 12), within=RECOVERY_SECONDS, at=rows_pod)
    chaos.until(lambda: chaos.catalog_signing() == {True}, "the catalog did not sign again once its store was unsealed", within=RECOVERY_SECONDS)
    drills.serving(table)
    drills.append(table, range(12, 16))

    assert isinstance(ridden, Commit), f"a write the catalog could announce on the key it held answered {ridden}"
    assert _refused(refused), f"a write the catalog could not announce answered {refused}"
    drills.assert_correct([table])


def test_a_catalog_killed_mid_commit_keeps_one_history_and_the_estate_recovers_correct(drills: Drills) -> None:
    """Four writers append to one table while the catalog is killed, again until one of them loses an answer."""
    catalog = Workload(kind="deployment", name=chaos.CATALOG)
    table = drills.make("kill")
    named = "$".join(table)
    stop = threading.Event()
    flying = [0]
    failed: list[Exception] = []
    lock = threading.Lock()

    def landed() -> int:
        return sum(1 for commit in drills.commits if commit.table == named)

    def lost() -> list[str]:
        return [run.run_id for run in drills.unanswered if run.job == f"c5-{table[-1]}"]

    def writing(holds: Callable[[], bool]) -> Callable[[], bool]:
        """`holds`, which raises a writer's own error once a writer has failed for a reason no outage explains."""

        def check() -> bool:
            if failed:
                raise failed[0]
            return holds()

        return check

    def writer() -> None:
        while not stop.is_set():
            with lock:
                flying[0] += 1
            try:
                made = drills.try_append(table, range(1))
            except Exception as error:  # noqa: BLE001 — handed to the drill's own thread, which raises it
                failed.append(error)
                return
            finally:
                with lock:
                    flying[0] -= 1
            if made is None:
                time.sleep(0.5)

    writers = [threading.Thread(target=writer) for _ in range(4)]
    for thread in writers:
        thread.start()
    try:
        chaos.until(writing(lambda: landed() >= 10), "the writers committed nothing before the kill", within=RECOVERY_SECONDS, every=0.2)
        for _ in range(KILLS):
            chaos.until(writing(lambda: flying[0] >= 2), "no commit was in flight to kill", within=RECOVERY_SECONDS, every=0.01)
            chaos.killed(catalog, container="catalog")
            drills.serving(table)
            if lost():
                break
        before = landed()
        chaos.until(writing(lambda: landed() >= before + 10), "the writers committed nothing after the kill", within=RECOVERY_SECONDS, every=0.2)
    finally:
        stop.set()
        for thread in writers:
            thread.join(timeout=120)

    assert failed == [], f"a writer failed the way no outage explains: {failed[0]!r}"
    assert lost(), f"none of {KILLS} kills met a commit in flight, so none lost a commit's answer"
    drills.assert_correct([table])
