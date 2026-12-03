"""A pipeline or the console follows new commits at the catalog's commit feed (ADR 0231, [[LH-629]]).

`GET /management/v1/commit-events` reads the commit topic's durable stream by sequence, as the control poll reads the
control topic's (ADR 0216): the cursor it answers is the stream's sequence, the same on every replica, so any replica
answers any cursor, and ``reset`` says the stream no longer holds what followed it. A caller naming no cursor is
answered the newest page, and one naming 0 reads from the oldest message the stream still holds. An event is served as it was
published, the envelope with the OpenLineage event its producer signed inside, unchanged; only to a caller who may see
every table it names, judged at each read, so a revoked grant takes effect at the next read; and only where it matches
the ``table`` and ``namespace`` filters, a page that served nothing still moving the cursor; the filters are applied
before a signature is checked or a table judged. An account holding the estate's event-feed relation reads every event.
A forged event is passed over, and one whose signers' keys cannot be read yet ends the page before it; each replica
judges a message once and counts what it passes over once. A replica serves as many pages at once as its seats allow,
apart from its writes, and a catalog named no bus answers 503.

Driven through the catalog's doors over HTTP: the governed catalog as deployed (a loopback Dex, a real OpenFGA, its
database, moto) announcing every write through its real emitter on a bus double whose stream the door reads
(`tests.bus_double.BusDouble`); and, for the cursor and the signatures, the real catalog app built twice, each under its
own lifespan, on one bus, standing for two replicas, the keys read from the suite's secret store double.
"""

import asyncio
import copy
import importlib
import json
import logging
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final, override

import httpx
import httpx2
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode

from catalog.api import load_shed
from catalog.api.authz import decisions
from catalog.api.v1.endpoints import commit_events
from catalog.core.config import get_settings
from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import OwedPublisher
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.bus import StreamPage
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction
from lakehouse.governed.signing_key import signing_public_secret
from tests.app_state import app_of
from tests.bus_double import BusDouble, session_holding
from tests.exported_points import Exported
from tests.governed_catalog import GovernedCatalog
from tests.secret_store_double import SecretStoreDouble


_FEED: Final = "/management/v1/commit-events"
_TOPIC: Final = "lineage.events.v1"
_ARROW: Final = {"Content-Type": ARROW_STREAM_MEDIA_TYPE}
_RAW, _DERIVED = "lance_catalog$db$raw", "lance_catalog$db$derived"


def _rows(*ids: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(ids, pa.int64())}))


def _run(label: str, *inputs: str) -> dict[str, str]:
    """The Context a pipeline's write names its run in, each input read at version 1."""
    named = [{"table": name.split("$"), "version": 1} for name in inputs]
    return {**_ARROW, "x-rask-run-id": "4c1e3c6a-6d0b-4e0f-9a51-3b7e0f0d2a11", "x-rask-job-namespace": "pipelines", "x-rask-job": label} | (
        {"x-rask-inputs": json.dumps(named)} if named else {}
    )


@pytest.fixture
def bus() -> BusDouble:
    """The bus the catalog announces on, whose stream the feed reads."""
    return BusDouble()


@pytest.fixture
def catalog(governed_catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> GovernedCatalog:
    """The governed catalog announcing every write through its real emitter on ``bus``, and reading the feed off it;
    alice holds namespaces ``lance_catalog$db`` and ``lance_catalog$other``."""
    state = app_of(governed_catalog.client).state
    publisher = OwedPublisher(bus, state.database, timeout_seconds=5.0, lineage_topic=_TOPIC)
    wiring = LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog")
    monkeypatch.setattr(state, "lineage_emitter", make_emitter(enabled=True, publisher=publisher, wiring=wiring), raising=False)
    monkeypatch.setattr(state, "owed_publisher", publisher, raising=False)
    monkeypatch.setattr(state, "bus", bus, raising=False)
    for namespace in ("db", "other"):
        assert governed_catalog.create_in_the_estate("alice", namespace).status_code == 200
    return governed_catalog


def _read(catalog: GovernedCatalog, user_id: str, **params: Any) -> dict[str, Any]:  # noqa: ANN401 — the door's query
    answer = catalog.client.get(_FEED, params=params, headers=catalog.bearer(user_id))
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


def _written(page: dict[str, Any]) -> list[tuple[str, str]]:
    """Each served event as the table it wrote and its operation."""
    found = []
    for served in page["events"]:
        event = served["event"]["data"]
        dataset = event["outputs"][0] if "outputs" in event else event["dataset"]
        lance = (event.get("run") or {}).get("facets", {}).get("rask_lance") or dataset["facets"]["rask_lance"]
        found.append((dataset["name"], lance["operation"]))
    return found


def _grant(catalog: GovernedCatalog, table: str, user_id: str, *, door: str = "grant") -> None:
    catalog.ok(f"/management/v1/table/{table}/access/{door}", "alice", json={"user": f"dex~{user_id}", "relation": "reader"})


def _refusal(answer: httpx2.Response) -> tuple[int, str | None, int | None, str | None]:
    return answer.status_code, answer.headers.get("content-type"), answer.json().get("code"), answer.headers.get("Retry-After")


def test_a_commit_is_served_to_a_reader_of_its_tables_as_the_bus_took_it(catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> None:
    """And a page the bus does not answer is the spec's 503 code 17, told when to try again, and counted; a catalog named
    no bus answers the same 503, never a cursor that would move a follower back, and counts no unread stream."""
    exported = Exported()
    monkeypatch.setattr(commit_events, "_unreadable", exported.meter.create_counter("catalog.commit_feed.unreadable"))
    catalog.ok(f"/v1/table/{_RAW}/create", "alice", content=_rows(1, 2), headers=_ARROW)
    catalog.ok(f"/v1/table/{_DERIVED}/create", "alice", content=_rows(1), headers=_run("clean", _RAW))
    for table in (_RAW, _DERIVED):
        _grant(catalog, table, "bob")

    page = _read(catalog, "bob")
    bus.down = True
    away = catalog.client.get(_FEED, headers=catalog.bearer("bob"))
    monkeypatch.setattr(app_of(catalog.client).state, "bus", None)
    unnamed = catalog.client.get(_FEED, params={"since": page["cursor"]}, headers=catalog.bearer("bob"))

    taken = [sent.envelope for sent in bus.sent if sent.topic == _TOPIC]
    derived = taken[-1]["data"]
    assert ([served["event"] for served in page["events"]], page["cursor"], page["reset"]) == (taken, 2, False)
    assert (derived["run"]["facets"]["parent"]["job"]["name"], [dataset["name"] for dataset in derived["inputs"]]) == ("clean", [_RAW])
    assert [_refusal(away), _refusal(unnamed)] == [(503, "application/problem+json", 17, "5")] * 2
    assert exported.points("catalog.commit_feed.unreadable") == [({}, 1)]


class _HeldBus(BusDouble):
    """A bus whose reads wait until the test lets them go, so the test holds pages of the feed in flight."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = 0
        self.held = asyncio.Event()

    @override
    async def read(self, stream: str, subject: str, *, after: int, limit: int, oldest: bool = False) -> StreamPage:
        self.reading += 1
        await self.held.wait()
        return await super().read(stream, subject, after=after, limit=limit, oldest=oldest)


def test_a_page_past_the_feeds_seats_is_answered_429_and_counted_while_the_writes_keep_theirs(
    catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two seats, both held by pages whose reads wait: the next page is refused 429 with ``Retry-After`` and counted, a
    bulk write still commits, and once the pages are answered a seat is free again."""
    exported = Exported()
    monkeypatch.setattr(load_shed, "_pages_shed", exported.meter.create_counter("catalog.commit_feed.shed"))
    state = app_of(catalog.client).state
    held = _HeldBus()
    monkeypatch.setattr(state, "bus", held)
    monkeypatch.setattr(state, commit_events.SEATS_STATE, load_shed.commit_feed_seats(2))
    catalog.ok(f"/v1/table/{_RAW}/create", "alice", content=_rows(1), headers=_ARROW)
    portal = catalog.client.portal
    assert portal is not None, "the pages wait on the app's own loop"
    with ThreadPoolExecutor(3) as pool:
        waiting = [pool.submit(catalog.client.get, _FEED, headers=catalog.bearer("alice")) for _ in range(2)]
        deadline = time.monotonic() + 10
        while held.reading < 2:
            assert time.monotonic() < deadline, "the two pages never reached the bus"
            time.sleep(0.01)
        try:
            # From a thread of its own and bounded: a page admitted past the seats waits on the held bus with the others.
            third = pool.submit(catalog.client.get, _FEED, headers=catalog.bearer("alice"))
            try:
                refused: tuple[object, ...] = _refusal(third.result(timeout=5))
            except TimeoutError:
                refused = ("admitted, and waiting on the bus with the seated pages",)
            written = catalog.client.post(f"/v1/table/{_DERIVED}/create", content=_rows(1), headers=_ARROW | catalog.bearer("alice"))
        finally:
            portal.call(held.held.set)
        answered = [page.result(timeout=10).status_code for page in waiting]
    seated_again = catalog.client.get(_FEED, headers=catalog.bearer("alice"))

    assert refused == (429, "application/problem+json", int(ErrorCode.THROTTLING), "1")
    assert (written.status_code, answered, seated_again.status_code) == (200, [200, 200], 200)
    assert exported.points("catalog.commit_feed.shed") == [({}, 1)]


def test_a_reader_is_served_only_while_it_holds_a_grant_on_every_table_an_event_names(catalog: GovernedCatalog, bus: BusDouble) -> None:
    """An event naming a dataset no table uuid identifies, here an input whose name resolved to nothing when it was
    announced, is served to no per-table reader, whatever it holds on the rest."""
    catalog.ok(f"/v1/table/{_RAW}/create", "alice", content=_rows(1), headers=_ARROW)
    announced = copy.deepcopy(bus.sent[-1].envelope)
    announced["id"] = "with-an-unidentified-input"
    announced["data"]["inputs"] = [{"namespace": "lance-namespace://localhost/api/catalog", "name": "lance_catalog$other$secret_input", "facets": {}}]
    bus.take(_TOPIC, announced)
    _grant(catalog, _RAW, "bob")
    granted = (_read(catalog, "bob"), _written(_read(catalog, "carol")))
    _grant(catalog, _RAW, "bob", door="revoke")

    revoked = _read(catalog, "bob")

    assert ([served["seq"] for served in granted[0]["events"]], granted[1]) == ([1], [])
    assert (_written(revoked), revoked["cursor"]) == ([], 2)


def test_the_filters_keep_a_tables_or_a_namespaces_events_and_a_page_that_served_none_moves_the_cursor(
    catalog: GovernedCatalog, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that served events is audited under the door's name; a page that served none and reset nothing is not, so
    a polling follower does not flood the trail. The filter is applied before a table is judged: a page filtered to one
    table asks OpenFGA about that table alone, whatever else its events name."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    other = "lance_catalog$other$t"
    catalog.ok(f"/v1/table/{_RAW}/create", "alice", content=_rows(1), headers=_ARROW)
    catalog.ok(f"/v1/table/{other}/create", "alice", content=_rows(1), headers=_ARROW)
    catalog.ok(f"/v1/table/{other}/insert", "alice", content=_rows(2), headers=_ARROW)
    catalog.ok(f"/v1/table/{_RAW}/insert", "alice", content=_rows(2), headers=_ARROW)
    asked: list[str] = []
    judging = decisions.Authorization.batch_check

    async def counting(self: decisions.Authorization, relation: str, objects: Sequence[str]) -> dict[str, bool]:
        asked.extend(objects if relation == "can_get_metadata" else [])
        return await judging(self, relation, objects)

    monkeypatch.setattr(decisions.Authorization, "batch_check", counting)

    of_raw = _read(catalog, "alice", table=_RAW)
    judged_for_raw = set(asked)
    of_other = _read(catalog, "alice", namespace="lance_catalog$other")
    quiet = _read(catalog, "alice", table=_RAW, since=1, limit=2)
    absent = catalog.client.get(_FEED, params={"table": "lance_catalog$db$nothing"}, headers=catalog.bearer("alice"))
    unseen = catalog.client.get(_FEED, params={"table": _RAW}, headers=catalog.bearer("carol"))

    assert _written(of_raw) == [(_RAW, "create_table"), (_RAW, "insert")]
    assert judged_for_raw == {fga_ids.table_object(catalog.uuid("table", _RAW, "alice"))}
    assert _written(of_other) == [(other, "create_table"), (other, "insert")]
    audited = [
        (record.__dict__["audit.door"], record.__dict__["audit.delivered"], record.__dict__["audit.reset"])
        for record in caplog.records
        if record.name == AUDIT_LOGGER and record.__dict__.get("audit.action") == AuditAction.EVENT_STREAM_OPENED
    ]
    assert (quiet["events"], quiet["cursor"]) == ([], 3)
    assert [(answer.status_code, answer.json()["code"]) for answer in (absent, unseen)] == [(404, 4), (404, 4)]
    assert audited == [("commit-events", 2, False), ("commit-events", 2, False)]


def test_the_event_feed_account_reads_every_event_and_one_naming_no_table(catalog: GovernedCatalog, bus: BusDouble) -> None:
    catalog.ok(f"/v1/table/{_RAW}/create", "alice", content=_rows(1), headers=_ARROW)
    tableless = {"eventType": "COMPLETE", "eventTime": "2026-11-30T12:00:00+00:00", "run": {"runId": "r-1", "facets": {}}, "job": {}, "outputs": []}
    bus.take(_TOPIC, {"specversion": "1.0", "id": "r-1@COMPLETE", "source": "rask/elsewhere", "type": "rask.lineage.run.complete.v1", "data": tableless})
    catalog.store.write((catalog.person("erin"), "event_reader", "estate:rask"))

    every = _read(catalog, "erin")
    owner = _read(catalog, "alice")

    assert ([served["seq"] for served in every["events"]], [served["seq"] for served in owner["events"]]) == ([1, 2], [1])


def test_a_page_judged_per_table_names_at_most_one_batch_of_tables(catalog: GovernedCatalog, bus: BusDouble) -> None:
    """One batch being `fga_reads.CHECKS_PER_BATCH` tables, a read after a cursor ends before the announcement naming
    one table more, which the next page starts at; the newest-messages read serves the newest announcements naming one
    batch, its cursor at the head; and the event-feed account's page is bounded by ``limit`` alone. Bob holds every
    table but one, so its announcement is asked about and hidden wherever it falls."""
    batch = fga_reads.CHECKS_PER_BATCH
    uuids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(batch + 5)]
    for n, table_uuid in enumerate(uuids):
        bus.take(
            _TOPIC, {"specversion": "1.0", "id": f"run-{n}@COMPLETE", "source": "rask", "type": "rask.lineage", "data": _announcement(n, "alice", table_uuid)}
        )
    catalog.store.write(*((catalog.person("bob"), "reader", fga_ids.table_object(table_uuid)) for table_uuid in uuids if table_uuid != uuids[7]))
    catalog.store.write((catalog.person("erin"), "event_reader", "estate:rask"))

    every = _read(catalog, "erin", since=0, limit=commit_events.MAX_LIMIT)
    oldest = _read(catalog, "bob", since=0, limit=commit_events.MAX_LIMIT)
    rest = _read(catalog, "bob", since=oldest["cursor"], limit=commit_events.MAX_LIMIT)
    newest = _read(catalog, "bob", limit=commit_events.MAX_LIMIT)

    seqs = [served["seq"] for served in every["events"]]
    hidden = seqs[7]
    assert (len(seqs), every["cursor"]) == (len(uuids), seqs[-1])
    assert ([served["seq"] for served in oldest["events"]], oldest["cursor"]) == ([seq for seq in seqs[:batch] if seq != hidden], seqs[batch - 1])
    assert ([served["seq"] for served in rest["events"]], rest["cursor"]) == (seqs[batch:], seqs[-1])
    assert ([served["seq"] for served in newest["events"]], newest["cursor"]) == ([seq for seq in seqs[-batch:] if seq != hidden], seqs[-1])


# --- Two replicas on one bus, verifying what they serve ---------------------------------------------------------------

CATALOG = "kubernetes~system:serviceaccount:default:rask-sa-catalog"
MAINTENANCE = "kubernetes~system:serviceaccount:default:rask-sa-maintenance"
_TABLE_UUID = "0b7f6a0e-6a52-4c7a-9a64-3f2d6a1c9e10"


def _announcement(n: int, author: str, table_uuid: str) -> dict[str, Any]:
    """An OpenLineage run announcing version ``n`` of the table ``table_uuid``, authored by ``author``."""
    output = {"namespace": "lance-namespace://catalog", "name": "lance_catalog$db$t", "facets": {"rask_lance": {"tableUuid": table_uuid}}}
    facets = {"rask_author": {"name": author, "sub": author}, "rask_lance": {"operation": "insert", "version": n}}
    return {"eventType": "COMPLETE", "eventTime": "2026-11-30T12:00:00+00:00", "run": {"runId": f"run-{n}", "facets": facets}, "outputs": [output]}


class _Replicas:
    """Two catalog replicas on one bus, and the signers the estate lists."""

    def __init__(self, bus: BusDouble, replicas: tuple[TestClient, TestClient], signers: dict[str, Any]) -> None:
        self.bus = bus
        self.replicas = replicas
        self.signers = signers

    def publish(self, *events: dict[str, Any]) -> None:
        """Put ``events`` on the commit topic's stream, each in an envelope as its producer publishes it."""
        for event in events:
            self.bus.take(_TOPIC, {"specversion": "1.0", "id": f"{event['run']['runId']}@COMPLETE", "source": "rask", "type": "rask.lineage", "data": event})

    def signed(self, n: int, by: str, table_uuid: str = _TABLE_UUID) -> dict[str, Any]:
        return self.signers[by].sign(_announcement(n, by, table_uuid))

    def read(self, replica: int, since: int | None, limit: int = 100, **filters: str) -> tuple[list[int], int, bool]:
        answer = self.replicas[replica].get(_FEED, params={"limit": limit, **filters} | ({} if since is None else {"since": since}))
        assert answer.status_code == 200, answer.text
        body = answer.json()
        return [served["seq"] for served in body["events"]], body["cursor"], body["reset"]


@pytest.fixture
def replicas(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    two_stores: Any,  # noqa: ANN401 — the catalog suite's TwoStores
    event_signer: Any,  # noqa: ANN401 — the root conftest's EventSigner factory
    secret_store: SecretStoreDouble,
    respx_allows_unused_routes: None,
) -> Iterator[_Replicas]:
    """The catalog app built twice from its module, as two pods build it, each started by its own lifespan on the one
    bus; the doors verify every event under an enforcing rule, each start reading the signers' keys from the store. A
    service with a secret store signs its store requests with its ServiceAccount token alone, exchanged on the module's
    moto STS, as the deployed catalog's is."""
    import catalog.main

    signers = {identity: event_signer(identity) for identity in (CATALOG, MAINTENANCE)}
    projected = tmp_path / "projected-rask-object-store-token"
    projected.write_text("projected-for-rask-object-store")
    monkeypatch.delenv("LANCE_S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("LANCE_S3_SECRET_ACCESS_KEY", raising=False)
    env = {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path / "warehouse"),
        "LANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(projected),
        "LANCE_S3_STS_ENDPOINT": two_stores.url,
        "LANCE_S3_ASSUME_ROLE_ARN": two_stores.role_on(two_stores.estate_bucket),
        "RASK_BUS_URL": "nats://bus.test:4222",
        "RASK_BUS_USER": "catalog",
        "RASK_SIGNATURE_DOORS": "enforce",
        "RASK_EVENT_SIGNERS": json.dumps([CATALOG, MAINTENANCE]),
        "RASK_EVENT_DELEGATORS": json.dumps([CATALOG]),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for signer in signers.values():
        secret_store.hold(signing_public_secret(signer.identity), {"keys": signer.public})
    # The key every announcement's run id is derived under, which each start reads from the store.
    secret_store.hold("commit-id-key", {"key": "ab" * 32})
    bus = BusDouble()
    apps = []
    for _ in range(2):
        get_settings.cache_clear()
        importlib.reload(catalog.main)
        apps.append(catalog.main.app)
    # A reload rebinds the module's names, which both apps' lifespans read, so the bus is named once both are built.
    monkeypatch.setattr(catalog.main, "bus_session", session_holding(bus))
    try:
        with TestClient(apps[0]) as first, TestClient(apps[1]) as second:
            yield _Replicas(bus, (first, second), signers)
    finally:
        # The module is built again without this test's settings, for the tests after it.
        for name in env:
            monkeypatch.delenv(name)
        get_settings.cache_clear()
        importlib.reload(catalog.main)
        get_settings.cache_clear()


def test_a_follower_handed_to_another_replica_misses_nothing_and_resets_only_when_the_stream_moved_on(
    replicas: _Replicas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that answers ``reset`` is counted under an outcome of its own."""
    exported = Exported()
    monkeypatch.setattr(commit_events, "_pages", exported.meter.create_counter("catalog.commit_feed.pages"))
    replicas.publish(*(replicas.signed(n, CATALOG) for n in (1, 2, 3)))
    seen, cursor, reset = replicas.read(0, 0)
    replicas.publish(replicas.signed(4, MAINTENANCE), replicas.signed(5, CATALOG))

    handed_on = replicas.read(1, cursor)
    replicas.bus.expire_through(4)
    after_expiry = replicas.read(0, cursor)
    replicas.publish(replicas.signed(6, CATALOG))
    from_the_oldest = replicas.read(1, 0, limit=1)
    newest = replicas.read(0, None, limit=1)

    assert (seen, reset) == ([1, 2, 3], False)
    assert handed_on == ([4, 5], 5, False)
    assert after_expiry == ([5], 5, True)
    assert (from_the_oldest, newest) == (([5], 5, False), ([6], 6, False))
    assert exported.points("catalog.commit_feed.pages") == [({"lance.catalog.outcome": "read"}, 4), ({"lance.catalog.outcome": "reset"}, 1)]


def test_each_replica_judges_a_message_once_and_one_whose_keys_cannot_be_read_yet_again_once_they_can(
    replicas: _Replicas, secret_store: SecretStoreDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forged event and a message that is no announcement are passed over and counted once a replica, however often
    they are read; a signature is checked once a replica, except while its signers' keys cannot be read, which ends the
    page before the event until they can."""
    exported = Exported()
    monkeypatch.setattr(commit_events, "_checks", exported.meter.create_counter("catalog.commit_feed.signature_checks"))
    monkeypatch.setattr(commit_events, "_events", exported.meter.create_counter("catalog.commit_feed.events"))
    forged = {**replicas.signed(2, CATALOG), "eventTime": "2026-11-30T13:00:00+00:00"}
    replicas.publish(replicas.signed(1, CATALOG), forged)
    replicas.bus.take(_TOPIC, {"specversion": "1.0", "id": "no-announcement"})
    replicas.publish(replicas.signed(4, MAINTENANCE))
    keys = secret_store.hold(signing_public_secret(CATALOG), httpx.Response(503))
    readable = SecretStoreDouble.held({"keys": replicas.signers[CATALOG].public})
    keys.side_effect = [httpx.Response(503), readable, readable]
    held = replicas.read(1, 0)

    served = [replicas.read(1, held[1]), replicas.read(1, held[1]), replicas.read(0, 0)]

    assert held == ([], 0, False)
    assert served == [([1, 4], 4, False)] * 3
    assert exported.points("catalog.commit_feed.signature_checks") == [({}, 1 + 3 + 3)]
    outcomes = [(point[0]["lance.catalog.outcome"], point[1]) for point in exported.points("catalog.commit_feed.events")]
    assert outcomes == [("refused", 2), ("served", 6), ("unparseable", 2)]


def test_a_filtered_page_checks_no_signature_of_an_event_naming_other_tables(replicas: _Replicas, monkeypatch: pytest.MonkeyPatch) -> None:
    exported = Exported()
    monkeypatch.setattr(commit_events, "_checks", exported.meter.create_counter("catalog.commit_feed.signature_checks"))
    first = replicas.replicas[0]
    followed = "lance_catalog$db$followed"
    assert first.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    assert first.post(f"/v1/table/{followed}/create", content=_rows(1), headers=_ARROW).status_code == 200
    uuid = first.post(f"/v1/table/{followed}/describe", json={}).json()["properties"]["rask.uuid"]
    replicas.publish(replicas.signed(1, CATALOG, uuid), replicas.signed(2, CATALOG), replicas.signed(3, MAINTENANCE), replicas.signed(4, MAINTENANCE, uuid))

    page = replicas.read(1, 0, table=followed)

    assert (page, exported.points("catalog.commit_feed.signature_checks")) == (([1, 4], 4, False), [({}, 2)])
