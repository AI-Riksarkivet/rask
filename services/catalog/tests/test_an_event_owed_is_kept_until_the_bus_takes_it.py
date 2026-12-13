"""Every event the catalog announces is a row it owes the bus, kept until the bus takes it (ADR 0230 §7, LH-624).

A change whose own record is a row of the catalog's database writes its event in the same transaction, so a change that
rolled back announces nothing. One event id is one row, and what goes out under an id is that row's own body. What the
catalog owes and has not sent is measured with its age, by the replica that ran the relay's window and by no other. An
event the bus can never take is refused, listed at its door, and sent once an operator asks for it again or ended. The
catalog's own timer runs the relay with no call from outside. A commit's announcement, owed right after a Lance commit
no transaction of the database can share, still reaches the bus once when no row of it can be written, and the door
answers as it would have.

Driven through the real app, governed as deployed (a loopback Dex and a real OpenFGA), on the catalog's own database, with
the connection to the bus a recording stand-in (`tests.bus_double`) and the relay ticked on the app's own loop, as its
timer runs it. The relay publishes what is owed at once (`LANCE_EVENTS_RELAY_GRACE_SECONDS=0`).
"""

import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from pydantic import BaseModel, ConfigDict

from catalog.api import events_relay
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.events.bus import MessageIdTakenError
from lakehouse.events.control_events import CONTROL_TOPIC, CatalogControlEvent
from lakehouse.governed.signing_key import SigningKeyUnavailableError
from lakehouse.process.request_commits import CommitMark, marking
from tests.bus_double import BusDouble, session_holding
from tests.exported_points import Exported
from tests.governed_catalog import ROWS, GovernedCatalog, governed_catalog_app
from tests.postgres_server import PostgresDatabase
from tests.undelivered_counts import counting, undelivered_counts


class _Estate:
    """The governed catalog with ``root`` its estate admin, the bus it publishes on, and its database as the superuser."""

    def __init__(self, catalog: GovernedCatalog, bus: BusDouble, database: PostgresDatabase) -> None:
        self.catalog = catalog
        self.bus = bus
        self.database = database

    def call(self, work: Any, *args: Any) -> Any:  # noqa: ANN401 — a coroutine function of the app's and what it answers
        """``work(*args)`` on the catalog's own loop."""
        portal = self.catalog.client.portal
        assert portal is not None, "the catalog's lifespan is not running"
        return portal.call(work, *args)

    def relay(self) -> events_relay.EventsRelayReport:
        """One tick of the relay of events owed, on the catalog's own loop."""
        from catalog import main
        from catalog.api.ticks import Tick
        from catalog.core.config import get_settings

        return self.call(events_relay.tick, Tick(main.app, get_settings()))

    def on_the_bus(self) -> list[tuple[str, str]]:
        """Each control event the bus took, as its action and the message id it went under."""
        return [(sent.event["action"], sent.message_id) for sent in self.bus.sent if sent.topic == CONTROL_TOPIC]

    def revoke(self, statement: LiteralString) -> None:
        """Run ``statement`` as the server's superuser, as an operator stages a fault of the database."""
        with psycopg.connect(self.database.url, autocommit=True) as superuser:
            superuser.execute(statement)


@contextmanager
def _estate(  # noqa: PLR0913 — the root conftest's fixtures and the relay's period
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
    *,
    # The period git gives the relay; its timer runs only where the test asks for `relay_on_its_timer`.
    relay_period: str = "10",
    **env: str,
) -> Generator[_Estate]:
    from catalog import main

    bus = BusDouble()
    monkeypatch.setattr(main, "bus_session", session_holding(bus))
    with governed_catalog_app(
        openfga_store,
        dex_issuer,
        tmp_path,
        monkeypatch,
        database_url=catalog_database.url,
        LANCE_S3_ENDPOINT=moto_url,
        LANCE_CONTROL_EMIT_ENABLED="true",
        RASK_BUS_URL="nats://bus.test:4222",
        RASK_BUS_USER="catalog",
        LANCE_EVENTS_RELAY_GRACE_SECONDS="0",
        LANCE_EVENTS_RELAY_PERIOD_SECONDS=relay_period,
        **env,
    ) as catalog:
        catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
        yield _Estate(catalog, bus, catalog_database)


@pytest.fixture
def estate(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401
    dex_issuer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> Iterator[_Estate]:
    with _estate(openfga_store, dex_issuer, tmp_path, monkeypatch, moto_url, catalog_database) as estate:
        yield estate


def test_a_catalog_given_no_relay_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """The relay alone judges what a door that stopped left filed: a catalog given a period of 0 runs none, so it is
    refused at its start, saying why."""
    from pydantic import ValidationError

    from catalog.core.config import Settings

    monkeypatch.setenv("LANCE_EVENTS_RELAY_PERIOD_SECONDS", "0")

    with pytest.raises(ValidationError, match="runs no relay of events owed"):
        Settings()


def test_a_change_that_rolled_back_produces_no_event(estate: _Estate) -> None:
    """A namespace's policy is a row, and its event is owed in the set's transaction: a set the database refuses rolls
    both back, so neither the door nor the relay ever puts a ``policy_set`` on the bus."""
    catalog = estate.catalog
    assert catalog.create_in_the_estate("root", "db").status_code == 200
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        superuser.execute("REVOKE INSERT, UPDATE ON rask.maintenance_policies FROM rask_catalog")

    refused = catalog.client.post("/management/v1/namespace/lance_catalog$db/policy/set", json={"retain_versions": 3}, headers=catalog.bearer("root"))
    estate.relay()

    assert refused.status_code == 500, refused.text
    assert [action for action, _id in estate.on_the_bus()] == ["namespace_created"]


def test_an_event_emitted_again_under_an_owed_id_goes_out_once_as_its_row_holds_it(estate: _Estate) -> None:
    """A row owed under an id is the event that id names: an emit under the same id with other content, as a finish of a
    filing sends the event its door planned, publishes the row's own body, and the relay sends nothing more."""
    from catalog import main

    first = CatalogControlEvent(action="warehouse_deleted", object_type="warehouse", object_id="warehouse:w", actor=None, extra={"objects_purged": 7})
    planned = first.model_copy(update={"extra": {"objects_purged": 0}})
    control, database = main.app.state.control_emitter, main.app.state.database

    async def owe_and_fail_to_send() -> None:
        async with database.writing() as session:
            owed = await control.owe(session, first)
        await control.send(owed)

    estate.bus.failing = TimeoutError("the bus did not answer")
    estate.call(owe_and_fail_to_send)
    estate.bus.failing = None

    estate.call(control.emit, planned)
    estate.relay()

    assert [(sent.message_id, sent.event["extra"]) for sent in estate.bus.sent] == [(first.event_id, {"objects_purged": 7})]


def test_an_event_of_a_request_past_its_deadline_still_reaches_the_bus(estate: _Estate) -> None:
    """A request past its deadline commits nothing more, and the change it made outside the database still stands: its
    event is published though no row can hold it, and the emit does not fail the door."""
    from catalog import main

    event = CatalogControlEvent(action="table_tag_updated", object_type="table", object_id="table:past-its-deadline", actor=None)

    async def emit_past_the_deadline() -> None:
        mark = CommitMark()
        marking(mark)
        mark.settle()
        await main.app.state.control_emitter.emit(event)

    estate.call(emit_past_the_deadline)

    assert [sent.message_id for sent in estate.bus.sent] == [event.event_id]


def test_what_is_owed_is_reported_by_the_replica_that_measured_it_until_another_runs_the_window_or_its_tick_fails(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change the bus did not take is owed, and the relay's measure says how many are owed, how long the oldest has
    been, and how many are refused. A replica another ran the window of drops its reading (the timer's ``elsewhere``),
    and so does one whose tick failed: a reading it kept would page on an estate others have drained."""
    exported = Exported()
    monkeypatch.setattr(events_relay, "_INSTRUMENTS", events_relay._instruments(exported.meter))
    estate.bus.failing = TimeoutError("the bus did not answer")
    assert estate.catalog.create_in_the_estate("root", "db").status_code == 200

    estate.relay()
    owed, oldest, refused = (exported.points(f"catalog.events_owed.{name}") for name in ("owed", "oldest_age", "refused"))
    events_relay.forget_backlog()
    forgotten = exported.points("catalog.events_owed.owed")
    estate.relay()
    measured_again = exported.points("catalog.events_owed.owed")
    estate.bus.failing = RuntimeError("the connection broke in a way nobody named")
    with pytest.raises(RuntimeError):
        estate.relay()

    assert (owed, refused, forgotten, measured_again) == ([({}, 1)], [({}, 0)], [], [({}, 1)])
    assert len(oldest) == 1 and 0 < oldest[0][1] < 60, oldest
    assert exported.points("catalog.events_owed.owed") == []


@pytest.mark.parametrize(
    ("refusal", "reason"),
    [
        pytest.param(ValueError("event payload is 921601 bytes (> 921600): events carry POINTERS, never data"), "oversize", id="past-the-bus-size"),
        pytest.param(MessageIdTakenError("the bus holds another message under the id"), "duplicate", id="its-id-taken"),
    ],
)
def test_a_refused_event_is_listed_at_its_door_and_sent_once_asked_for_again_or_ended(estate: _Estate, refusal: Exception, reason: str) -> None:
    """An event the bus can never take (its size, raised where the publish seam raises it, or its id held for another
    event) is refused and kept, and the relay goes on to the next row; the door lists it. Asked for again, the relay sends
    it under its own id; ended, it leaves the list and nothing sends it."""
    catalog, root = estate.catalog, estate.catalog.bearer("root")
    estate.bus.failing = refusal
    assert catalog.create_in_the_estate("root", "kept").status_code == 200
    assert catalog.create_in_the_estate("root", "ended").status_code == 200
    estate.relay()
    listed = catalog.client.get("/management/v1/events-owed/refused", headers=root)
    assert listed.status_code == 200, listed.text
    kept, ended = listed.json()["events"]
    estate.bus.failing = None

    retried = catalog.client.post(f"/management/v1/events-owed/{kept['event_id']}/retry", headers=root)
    gone = catalog.client.delete(f"/management/v1/events-owed/{ended['event_id']}", headers=root)
    gone_again = catalog.client.delete(f"/management/v1/events-owed/{ended['event_id']}", headers=root)
    estate.relay()

    assert [(event["type"], event["refusal"].split(":")[0]) for event in (kept, ended)] == [("rask.catalog.control.namespace_created.v1", reason)] * 2
    assert (retried.status_code, retried.json()) == (200, {"event_id": kept["event_id"], "state": "owed"})
    assert ((gone.status_code, gone.json()), gone_again.status_code) == ((200, {"event_id": ended["event_id"], "state": "ended"}), 404)
    assert estate.on_the_bus() == [("namespace_created", kept["event_id"])]
    assert catalog.client.get("/management/v1/events-owed/refused", headers=root).json() == {"events": [], "next": None}


def _never_signs(_event: dict[str, Any]) -> dict[str, Any]:
    raise SigningKeyUnavailableError("the catalog's signing key is unresolved")


@pytest.mark.parametrize(
    ("case", "counted"),
    [
        pytest.param("a-row-holds-it", {("publish", "true"): 1}, id="a-row-holds-it"),
        pytest.param("no-row-holds-it", {("publish", "false"): 1, ("no_row", "false"): 1}, id="no-row-holds-it"),
        pytest.param("unsigned", {("unsigned", "false"): 1}, id="withheld-unsigned"),
    ],
)
def test_an_event_that_did_not_reach_the_bus_is_counted_by_why_and_whether_a_row_holds_it(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, case: str, counted: dict[tuple[str, str], int]
) -> None:
    """``catalog.control_emit.failed`` says why an event did not reach the bus when it was announced and whether a row of
    events owed holds it for the relay, the two labels `ControlEventsLost` and `ControlEmitFailing` route on; every
    series is at 0 from the emitter's start."""
    from catalog import main
    from catalog.services.owed_control import OwedControlEmitter

    reader = InMemoryMetricReader()
    counting(monkeypatch, MeterProvider(metric_readers=[reader]))
    emitter = OwedControlEmitter(main.app.state.owed_publisher, sign=_never_signs if case == "unsigned" else None)
    at_start = undelivered_counts(reader, service="catalog", lane="control")
    estate.bus.failing = TimeoutError("the bus did not answer")
    if case == "no-row-holds-it":
        estate.revoke("REVOKE INSERT, UPDATE ON rask.events_owed FROM rask_catalog")

    estate.call(emitter.emit, CatalogControlEvent(action="table_tag_updated", object_type="table", object_id="table:acme$t", actor=None))

    nothing = {("publish", "true"): 0, ("publish", "false"): 0, ("unsigned", "false"): 0, ("no_row", "false"): 0}
    assert (at_start, undelivered_counts(reader, service="catalog", lane="control")) == (nothing, nothing | counted)


def _no_envelope(_envelope: object) -> str:
    raise ValueError("an envelope that does not serialize")


def _refused_by_its_schema(**_write: object) -> dict[str, object]:
    """A write's event with a member its schema refuses: an author with no subject."""
    from lakehouse.events.openlineage import author_facet

    return {"run": author_facet("https://example.invalid/catalog", "")}


#: The lineage lane's count of what did not reach the bus, every series at 0.
_NOTHING = frozendict(
    {("publish", "true"): 0, ("publish", "false"): 0, ("unsigned", "false"): 0, ("derive", "false"): 0, ("unbuilt", "false"): 0, ("no_row", "false"): 0}
)


class _Announcing(BaseModel):
    """One case of a commit's announcement: whether the lane is on, the row can be written and the bus takes the publish,
    and what follows: the announcements on the bus, the rows that hold one, and what is counted beyond 0."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    emitting: bool = True
    envelope_fails: bool = False
    event_unbuilt: bool = False
    row_refused: bool = False
    failing: Exception | None = None
    on_the_bus: int
    rows: int
    counted: dict[tuple[str, str], int] = {}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_Announcing(row_refused=True, on_the_bus=1, rows=0, counted={("no_row", "false"): 1}), id="no-row-the-bus-takes-it"),
        pytest.param(
            _Announcing(
                row_refused=True,
                failing=TimeoutError("the bus did not answer"),
                on_the_bus=0,
                rows=0,
                counted={("no_row", "false"): 1, ("publish", "false"): 1},
            ),
            id="no-row-the-bus-does-not-answer",
        ),
        pytest.param(_Announcing(failing=TimeoutError("the bus did not answer"), on_the_bus=0, rows=1, counted={("publish", "true"): 1}), id="a-row-holds-it"),
        pytest.param(_Announcing(emitting=False, on_the_bus=0, rows=0), id="emission-off"),
        pytest.param(_Announcing(envelope_fails=True, on_the_bus=0, rows=0, counted={("unbuilt", "false"): 1}), id="the-envelope-fails"),
        pytest.param(_Announcing(event_unbuilt=True, on_the_bus=0, rows=0, counted={("unbuilt", "false"): 1}), id="the-event-its-schema-refuses"),
    ],
)
def test_a_commits_announcement_is_published_held_and_counted_by_what_the_database_and_the_bus_take(  # noqa: PLR0913 — the root conftest's fixtures and the case
    openfga_store: Any,  # noqa: ANN401
    dex_issuer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
    case: _Announcing,
) -> None:
    """A commit's announcement whose row the database refuses after the commit is published once with no row behind it,
    as the catalog built it: named under the catalog's endpoint, at the version committed, for the caller, and counted as
    one no row holds however its publish went. One the bus does not take is held by its row for the relay and counted so;
    one whose event its schema refuses or that cannot be enveloped after the commit is withheld and counted; with emission off nothing is published or
    held. The door answers as it would have in every case."""
    from catalog.core.config import get_settings

    reader = InMemoryMetricReader()
    counting(monkeypatch, MeterProvider(metric_readers=[reader]))
    lane = "true" if case.emitting else "false"
    with _estate(openfga_store, dex_issuer, tmp_path, monkeypatch, moto_url, catalog_database, LANCE_LINEAGE_EMIT_ENABLED=lane) as estate:
        catalog = estate.catalog
        assert catalog.create_in_the_estate("root", "db").status_code == 200
        catalog.create_table("root", "lance_catalog$db$t")
        if case.row_refused:
            estate.revoke("REVOKE INSERT, UPDATE ON rask.events_owed FROM rask_catalog")
        if case.envelope_fails:
            from catalog.services import owed_lineage

            monkeypatch.setattr(owed_lineage, "owed_body", _no_envelope)
        if case.event_unbuilt:
            from catalog.core import lineage_emit

            monkeypatch.setattr(lineage_emit, "build_write_event", _refused_by_its_schema)
        estate.bus.failing = case.failing

        inserted = catalog.client.post(
            "/v1/table/lance_catalog$db$t/insert", content=ROWS, headers={**catalog.bearer("root"), "content-type": ARROW_STREAM_MEDIA_TYPE}
        )

        inserts = [
            sent.event
            for sent in estate.bus.sent
            if sent.topic == "lineage.events.v1" and "run" in sent.event and sent.event["run"]["facets"]["rask_lance"]["operation"] == "insert"
        ]
        with psycopg.connect(estate.database.url, autocommit=True) as superuser:
            rows = superuser.execute("SELECT count(*) FROM rask.events_owed WHERE topic = 'lineage' AND body LIKE '%insert.lance_catalog$db$t%'").fetchone()
        counts = undelivered_counts(reader, service="catalog", lane="lineage")
        dataset_namespace = get_settings().lineage_dataset_namespace

    assert (inserted.status_code, inserted.json()["version"], len(inserts), rows) == (200, 2, case.on_the_bus, (case.rows,)), inserted.text
    assert [
        (
            event["outputs"][0]["namespace"],
            event["outputs"][0]["name"],
            event["outputs"][0]["facets"]["version"]["datasetVersion"],
            event["run"]["facets"]["rask_author"]["sub"],
        )
        for event in inserts
    ] == [(dataset_namespace, "lance_catalog$db$t", "2", "dex~root")] * case.on_the_bus
    assert counts == _NOTHING | case.counted


def test_a_filed_marker_the_bus_did_not_take_is_held_and_counted_as_one_a_row_holds(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401
    dex_issuer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> None:
    """A drop's lifecycle marker, filed before the drop and published by its door after it, that the bus does not take
    stays owed for the relay and is counted on the lineage lane as one a row holds."""
    reader = InMemoryMetricReader()
    counting(monkeypatch, MeterProvider(metric_readers=[reader]))
    with _estate(openfga_store, dex_issuer, tmp_path, monkeypatch, moto_url, catalog_database, LANCE_LINEAGE_EMIT_ENABLED="true") as estate:
        catalog = estate.catalog
        assert catalog.create_in_the_estate("root", "db").status_code == 200
        catalog.create_table("root", "lance_catalog$db$t")
        estate.bus.failing = TimeoutError("the bus did not answer")

        dropped = catalog.client.post("/v1/table/lance_catalog$db$t/drop", json={}, headers=catalog.bearer("root"))

        with psycopg.connect(estate.database.url, autocommit=True) as superuser:
            held = superuser.execute("SELECT state FROM rask.events_owed WHERE topic = 'lineage' AND body LIKE '%drop_table%'").fetchall()
        counts = undelivered_counts(reader, service="catalog", lane="lineage")

    assert (dropped.status_code, held, counts) == (200, [("owed",)], _NOTHING | {("publish", "true"): 1}), dropped.text


def test_one_lanes_outage_holds_back_nothing_of_the_others(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401
    dex_issuer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> None:
    """With the lineage topic's stream away and the control topic's taking publishes, a relay pass sends every control
    event owed, though lineage rows written before them stay owed; once the lineage stream is back they go out too."""
    lineage_topic = "lineage.events.v1"
    with _estate(openfga_store, dex_issuer, tmp_path, monkeypatch, moto_url, catalog_database, LANCE_LINEAGE_EMIT_ENABLED="true") as estate:
        catalog, bus = estate.catalog, estate.bus
        bus.failing = TimeoutError("the bus did not answer")
        assert catalog.create_in_the_estate("root", "db").status_code == 200
        catalog.create_table("root", "lance_catalog$db$t")
        assert catalog.create_in_the_estate("root", "later").status_code == 200

        bus.failing_on = lineage_topic
        while_lineage_is_away = estate.relay()
        control_sent = [sent.message_id for sent in bus.sent if sent.topic == CONTROL_TOPIC]
        lineage_sent = [sent for sent in bus.sent if sent.topic == lineage_topic]
        bus.failing = None
        estate.relay()

    assert (while_lineage_is_away.stopped, lineage_sent) == (True, [])
    assert len(control_sent) >= 3
    assert [sent.message_id for sent in bus.sent if sent.topic == CONTROL_TOPIC] == control_sent
    assert [sent for sent in bus.sent if sent.topic == lineage_topic] != []


@pytest.mark.usefixtures("relay_on_its_timer")
def test_the_catalogs_timer_runs_the_relay_with_no_call_from_outside(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401
    dex_issuer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> None:
    """With a period in git, the catalog's timers keep the relay on a loop of the process: an event the bus did not take
    at its door reaches it once the bus is back, with nothing calling the tick."""
    with _estate(openfga_store, dex_issuer, tmp_path, monkeypatch, moto_url, catalog_database, relay_period="0.2") as estate:
        estate.bus.failing = TimeoutError("the bus did not answer")
        assert estate.catalog.create_in_the_estate("root", "db").status_code == 200
        estate.bus.failing = None
        deadline = time.monotonic() + 30
        while not estate.on_the_bus() and time.monotonic() < deadline:
            time.sleep(0.05)

        assert [action for action, _id in estate.on_the_bus()] == ["namespace_created"]
