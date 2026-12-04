"""A door that changes state files what it will announce before the change, as rows of the events the catalog owes, so a
door that stops after its change is still announced, once, by the catalog's relay of events owed ([[LH-576]], ADR 0205,
ADR 0230 §7).

Each door here is stopped where it would mark its first announcement owed, as a process ending between its change and
its announcement would stop it, so its rows stay ``intended``. Once they are older than a door can act, the relay judges
each by its evidence and sends what the store shows landed, as the event the door built: a control event under the id
the door gave it, a lineage marker at the time the door fixed, which its run id and so its id are derived from. A change
the store shows did not land is announced by nobody, and its rows are deleted. A door whose change is itself a row of
the catalog's database owes its event in that change's transaction, so it is stopped where it would send, with its row
already ``owed``, and the relay sends it.

Against the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a store of the test's
own ([[LH-235]]), on a real ``dir`` namespace and the catalog's own database, with the connection to the bus a recording
stand-in (`tests.bus_double`) and the relay ticked on the app's own loop, as its timer runs it.
"""

import contextlib
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import lance
import psycopg
import pyarrow as pa
import pytest
from announcement_filings import age_filings
from sqlalchemy import exc as sa_exc

from catalog.api import announcing, events_relay
from catalog.api.announcing import Filing
from catalog.core.config import get_settings
from catalog.services import announcement_intents
from catalog.services.owed_control import OwedControlEmitter
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.events.control_events import CONTROL_TOPIC
from lakehouse.naming import UUID_PROPERTY
from tests.bus_double import BusDouble, session_holding
from tests.governed_catalog import ROWS, GovernedCatalog, governed_catalog_app
from tests.postgres_server import PostgresDatabase


ADMIN, MEMBER, RECLAIMER = "alice", "carol", "maintenance"
LINEAGE_TOPIC = "lineage.events.v1"


class _Stopped(BaseException):
    """The process a door ran in ended here: no handler of the door's runs after it, so it marks and settles nothing. The
    app's outermost layer answers it 500, as it answers a panic."""


def _ended(*_args: object, **_kwargs: object) -> None:
    raise _Stopped


class _Estate:
    """The governed catalog, the bus it publishes on, and its database as the server's superuser."""

    def __init__(self, catalog: GovernedCatalog, bus: BusDouble, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
        self.catalog = catalog
        self.bus = bus
        self.database = database
        self._monkeypatch = monkeypatch

    def relay(self) -> events_relay.EventsRelayReport:
        """One tick of the relay of events owed, on the catalog's own loop."""
        from catalog import main
        from catalog.api.ticks import Tick

        portal = self.catalog.client.portal
        assert portal is not None, "the catalog's lifespan is not running"
        return portal.call(events_relay.tick, Tick(main.app, get_settings()))

    def judged(self) -> tuple[int, int, int, int]:
        """One relay tick's judging, as (filings judged, events sent, events unlanded, filings left)."""
        report = self.relay()
        return report.judged, report.sent, report.unlanded, report.left

    def told(self) -> list[tuple[str, str, Any]]:
        """Each control event the bus took: its action, the id it went under, and its event."""
        return [(sent.event["action"], sent.message_id, sent.event) for sent in self.bus.sent if sent.topic == CONTROL_TOPIC]

    def markers(self) -> list[tuple[str, str, str, str]]:
        """Each lineage marker the bus took: its operation, its table, the id it went under, and its time."""
        found = []
        for sent in self.bus.sent:
            if sent.topic != LINEAGE_TOPIC:
                continue
            event = sent.event
            dataset = event.get("dataset") or event["outputs"][0]
            lance_facet = dataset["facets"].get("rask_lance") or event["run"]["facets"]["rask_lance"]
            found.append((lance_facet["operation"], dataset["name"], sent.message_id, event["eventTime"]))
        return found

    def filed(self) -> list[tuple[str, str, dict[str, Any]]]:
        """Each event standing intended: its id, its lane and what it filed."""
        with psycopg.connect(self.database.url, autocommit=True) as superuser:
            return superuser.execute("SELECT event_id, topic, evidence FROM rask.events_owed WHERE state = 'intended' ORDER BY seq").fetchall()

    def age(self) -> None:
        age_filings(self.database.url)

    def stopped(self, method: str, path: str, body: dict[str, Any], *, at: str = "send") -> int:
        """Call the door with the first announcement it marks owed stopping it, then age what it filed past the lease;
        the door's status. ``at`` is the filing's step it stops at: ``send`` marks an
        event owed after its change, ``sent`` publishes one its change's transaction owed."""
        catalog = self.catalog
        with self._monkeypatch.context() as during:
            during.setattr(Filing, at, _ended)
            status = catalog.client.request(method, path, json=body, headers=catalog.bearer(ADMIN)).status_code
        self.age()
        return status


@pytest.fixture
def estate(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> Iterator[_Estate]:
    """alice's project acme with carol its member, alice's namespace ``lance_catalog$db``, and maintenance holding the estate's
    ``reclaimer`` role, which the trash release asks; what the bus took is cleared from here on."""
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
        LANCE_LINEAGE_EMIT_ENABLED="true",
        RASK_BUS_URL="nats://bus.test:4222",
        RASK_BUS_USER="catalog",
        LANCE_EVENTS_RELAY_GRACE_SECONDS="0",
    ) as catalog:
        catalog.store.write((catalog.person(ADMIN), "admin", "estate:rask"), (catalog.person(RECLAIMER), "reclaimer", "estate:rask"))
        made = catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer(ADMIN))
        assert made.status_code == 200, made.text
        made = catalog.create_in_the_estate(ADMIN, "db")
        assert made.status_code == 200, made.text
        catalog.store.write((catalog.person(MEMBER), "member", "project:acme"))
        bus.sent.clear()
        yield _Estate(catalog, bus, catalog_database, monkeypatch)


@pytest.mark.parametrize(
    ("revoked", "answered", "judged"),
    [
        pytest.param(MEMBER, 500, (1, 1, 0, 0), id="a-revoke-that-landed"),
        pytest.param(ADMIN, 409, (1, 0, 1, 0), id="the-last-admin-the-door-refused"),
    ],
)
def test_a_revoke_whose_door_stopped_after_it_is_announced_by_the_relay(
    estate: _Estate, revoked: str, answered: int, judged: tuple[int, int, int, int]
) -> None:
    """A revoke that landed tells its person once, under the id its door filed it with; one the door refused, which left
    its filing too, tells nobody and leaves nothing intended."""
    relation = "member" if revoked == MEMBER else "admin"

    status = estate.stopped("DELETE", "/management/v1/projects/acme/members", {"user": f"dex~{revoked}", "relation": relation})
    (filed_id, _topic, _filed), *_ = estate.filed()

    assert (status, estate.judged()) == (answered, judged)
    told = [(action, event_id, event["extra"].get("subject")) for action, event_id, event in estate.told()]
    assert told == ([("grant_revoked", filed_id, estate.catalog.person(MEMBER))] if revoked == MEMBER else [])
    assert (estate.filed(), estate.judged()) == ([], (0, 0, 0, 0))


def _revoke(estate: _Estate, monkeypatch: pytest.MonkeyPatch, *, stopped_at: str | None) -> int:
    """Revoke carol's membership of acme as alice, the door stopped where ``stopped_at`` says: ``"change"`` before its
    revoke lands, ``"send"`` after it and before the door marks its event owed; the door's status."""
    from lakehouse.governed import fga_writes

    catalog = estate.catalog
    with monkeypatch.context() as during:
        if stopped_at == "change":
            during.setattr(fga_writes, "delete_tuples", _ended)
        elif stopped_at == "send":
            during.setattr(Filing, "send", _ended)
        body = {"user": f"dex~{MEMBER}", "relation": "member"}
        return catalog.client.request("DELETE", "/management/v1/projects/acme/members", json=body, headers=catalog.bearer(ADMIN)).status_code


def test_a_retry_after_a_stale_filing_whose_change_did_not_land_is_told_once_its_own_lease_passed(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke stopped before its change leaves its event intended past its lease; its retry judges and settles that
    filing before it files (nothing landed, so it is deleted), files its own, makes the change and stops before telling
    it: the relay tells the person once, under the id the first attempt filed."""
    _revoke(estate, monkeypatch, stopped_at="change")
    ((first, _topic, _filed),) = estate.filed()
    estate.age()

    status = _revoke(estate, monkeypatch, stopped_at="send")
    estate.age()

    assert (status, estate.judged()) == (500, (1, 1, 0, 0))
    assert [(action, event_id) for action, event_id, _ in estate.told()] == [("grant_revoked", first)]
    assert estate.filed() == []


def test_a_retry_inside_the_lease_takes_the_filing_over_on_a_lease_of_its_own(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke stopped before its change leaves its event intended; a retry inside its lease takes that row over (its
    filing, owed from the retry's write), makes the change and stops before telling it. The relay judges the row on the
    retry's clock: not while the retry's lease runs, though the first attempt's has passed, and once it has, it tells the
    person once, under the id the first attempt filed."""
    from datetime import timedelta

    _revoke(estate, monkeypatch, stopped_at="change")
    ((first, _topic, _filed),) = estate.filed()
    age_filings(estate.database.url, by=timedelta(minutes=10))

    status = _revoke(estate, monkeypatch, stopped_at="send")
    age_filings(estate.database.url, by=timedelta(minutes=10))
    within = estate.judged()
    estate.age()

    assert (status, within, estate.judged()) == (500, (0, 0, 0, 0), (1, 1, 0, 0))
    assert [(action, event_id) for action, event_id, _ in estate.told()] == [("grant_revoked", first)]


def test_a_row_a_retry_takes_over_keeps_the_time_the_first_request_filed_at(estate: _Estate) -> None:
    """The first request may be the one that makes the change: a record the store stamped after it filed and before the
    retry did is that change's, so the row the retry takes over keeps the earlier filing time while it becomes the
    retry's filing."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from catalog import main
    from catalog.services import events_owed
    from catalog.services.events_owed import FiledEvent, OwedEvent

    event = OwedEvent(event_id="one-change", topic="control", body="{}")
    earlier, later = datetime(2026, 11, 30, 8, 0, tzinfo=UTC), datetime(2026, 11, 30, 8, 5, tzinfo=UTC)
    first, retry = uuid4(), uuid4()

    async def filed_twice() -> list[FiledEvent]:
        database = main.app.state.database
        for filing, at in ((first, earlier), (retry, later)):
            async with database.filing() as session:
                await events_owed.intend(session, filing, [(event, {"target": "table:taken-over", "filed_at": at.isoformat()})])
        async with database.reading() as session:
            return await events_owed.filed_on(session, "table:taken-over")

    portal = estate.catalog.client.portal
    assert portal is not None
    (row,) = portal.call(filed_twice)

    assert (row.filing, datetime.fromisoformat(row.evidence["filed_at"])) == (retry, earlier)


def test_a_retry_that_finds_the_change_landed_tells_it_once(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A co-admin's withdrawal stopped after its change leaves its event intended; the retry inside the lease files the
    same change under that event's id, takes the row over, finds nothing left to withdraw and sends nothing. The row it
    took over is not deleted as unsent, since the first attempt made that change: the relay tells the person once."""
    catalog = estate.catalog
    catalog.store.write((catalog.person("dave"), "admin", "project:acme"))
    body = {"user": "dex~dave", "relation": "admin"}
    with monkeypatch.context() as during:
        during.setattr(Filing, "send", _ended)
        catalog.client.request("DELETE", "/management/v1/projects/acme/members", json=body, headers=catalog.bearer(ADMIN))
    ((first, _topic, _filed),) = estate.filed()

    retried = catalog.client.request("DELETE", "/management/v1/projects/acme/members", json=body, headers=catalog.bearer(ADMIN))
    estate.age()

    assert (retried.status_code, estate.judged()) == (200, (1, 1, 0, 0))
    assert [(action, event_id) for action, event_id, _ in estate.told()] == [("grant_revoked", first)]


def test_a_door_whose_mark_failed_answers_and_the_relay_tells_its_change(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke that landed whose mark of its event owed the database did not answer once answers as before, and leaves
    its row intended rather than deleting it as unsent: the relay judges it landed and tells the person once."""
    from lance_namespace import ServiceUnavailableError

    from catalog.services import events_owed

    real, calls = events_owed.mark_owed, []

    async def unanswered_once(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — mark_owed's own arguments and answer
        calls.append(1)
        if len(calls) == 1:
            raise ServiceUnavailableError("the catalog's database did not answer")
        return await real(*args, **kwargs)

    monkeypatch.setattr(events_owed, "mark_owed", unanswered_once)
    status = _revoke(estate, monkeypatch, stopped_at=None)
    standing = [event_id for event_id, _topic, _filed in estate.filed()]
    estate.age()

    assert (status, len(standing), estate.judged()) == (200, 1, (1, 1, 0, 0))
    assert [(action, event_id) for action, event_id, _ in estate.told()] == [("grant_revoked", event_id) for event_id in standing]


@pytest.mark.parametrize(
    ("refused", "sent", "judged"), [pytest.param(False, 1, 0, id="stopped-after-its-record"), pytest.param(True, 0, 1, id="its-record-refused")]
)
def test_an_offboarding_whose_door_failed_is_announced_by_the_relay_only_once_its_record_committed(
    estate: _Estate, refused: bool, sent: int, judged: int
) -> None:
    """An offboarding is a row, so its event is owed in the transaction that records it: stopped after that committed, it
    is sent by the relay once, under the id its door filed it with; one whose record the database refused, which left its
    event intended, tells nobody once its lease has passed."""
    if refused:
        with psycopg.connect(estate.database.url, autocommit=True) as owner:
            owner.execute("ALTER TABLE rask.principals ADD CONSTRAINT no_record_lands CHECK (false) NOT VALID")
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        before = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()}

    with contextlib.suppress(sa_exc.IntegrityError):  # the test client raises what the door raised
        estate.stopped("DELETE", f"/management/v1/access/principals/dex~{MEMBER}", {}, at="sent")
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        (filed_id,) = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()} - before

    report = estate.relay()

    assert (report.sent, report.judged, report.unlanded) == (sent, judged, judged)
    assert [(action, event_id) for action, event_id, _ in estate.told()] == ([] if refused else [("principal_deleted", filed_id)])
    assert estate.relay().sent == 0


def _declared(catalog: GovernedCatalog) -> None:
    del catalog


def _created(catalog: GovernedCatalog) -> None:
    made = catalog.client.post("/v1/table/lance_catalog$db$t/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text


def _written_outside(catalog: GovernedCatalog) -> None:
    del catalog
    lance.write_dataset(
        pa.table({"id": pa.array([1, 2], pa.int64())}), f"{get_settings().root}/outside/t", data_storage_version="2.2", enable_stable_row_ids=True
    )


def _nested(catalog: GovernedCatalog) -> None:
    made = catalog.client.post("/v1/namespace/lance_catalog$db$sub/create", json={}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    made = catalog.client.post(
        "/v1/table/lance_catalog$db$sub$t/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    assert made.status_code == 200, made.text


def _in_a_warehouse(catalog: GovernedCatalog) -> None:
    """acme's warehouse ``wh-a`` on a bucket of its own, holding ``wh-a$db$t``."""
    catalog.serve_warehouse({"id": "wh-a", "project": "acme"})
    catalog.store.write(("project:acme", "project", "warehouse:wh-a"))
    made = catalog.client.post("/v1/namespace/wh-a$db/create", json={}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    made = catalog.client.post("/v1/table/wh-a$db$t/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text


@pytest.mark.parametrize(
    ("arranged", "kind", "name", "action"),
    [
        pytest.param(_created, "table", "lance_catalog$db$t", "table_protected", id="a-table"),
        pytest.param(_declared, "namespace", "lance_catalog$db", "namespace_protected", id="a-namespace"),
    ],
)
def test_a_protection_whose_door_stopped_after_it_landed_is_announced_by_the_relay(  # noqa: PLR0913 — the fixtures and the case
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, arranged: Callable[[GovernedCatalog], None], kind: str, name: str, action: str
) -> None:
    """A table's or a namespace's protection is a row of the catalog's database, so its event is owed in the transaction
    that arms it (ADR 0230 §7): a door stopped once that transaction committed has armed it, and the relay sends its
    event once, under the id the door owed it with, naming the object as the door named it."""
    catalog = estate.catalog
    arranged(catalog)
    uuid = catalog.uuid(kind, name, ADMIN)
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        before = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()}
    estate.bus.sent.clear()
    with monkeypatch.context() as during:
        during.setattr(OwedControlEmitter, "send", _ended)
        status = catalog.client.post(f"/management/v1/{kind}/{name}/protection", json={"protected": True}, headers=catalog.bearer(ADMIN)).status_code
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        owed = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()} - before

    report = estate.relay()

    assert (status, len(owed), report.sent) == (500, 1, 1), "the arming's event was owed by no row, so the relay had nothing to send"
    told = [(told_action, event_id, event["object_id"], event["object_name"]) for told_action, event_id, event in estate.told()]
    assert told == [(action, *owed, f"{kind}:{uuid}", name)]
    armed = catalog.client.get(f"/management/v1/{kind}/{name}/protection", headers=catalog.bearer(ADMIN))
    assert (armed.status_code, armed.json()["protected"], estate.relay().sent) == (200, True, 0)


_CASCADE = {"behavior": "Cascade"}


@pytest.mark.parametrize(
    ("arranged", "door", "body", "kept", "operation", "named", "told", "unlanded"),
    [
        pytest.param(
            _declared, "POST /v1/table/lance_catalog$db$t/declare", {}, False, "declare_table", "lance_catalog$db$t", "table_declared", 0, id="declare"
        ),
        pytest.param(
            _written_outside,
            "POST /v1/table/lance_catalog$db$t/register",
            {"location": "outside/t"},
            False,
            "register_table",
            "lance_catalog$db$t",
            "table_registered",
            0,
            id="register",
        ),
        pytest.param(
            _created,
            "POST /v1/table/lance_catalog$db$t/rename",
            {"new_table_name": "u"},
            False,
            "rename_table",
            "lance_catalog$db$u",
            "table_renamed",
            0,
            id="rename",
        ),
        pytest.param(_created, "POST /v1/table/lance_catalog$db$t/drop", {}, False, "drop_table", "lance_catalog$db$t", "table_dropped", 0, id="drop"),
        pytest.param(
            _created,
            "POST /v1/table/lance_catalog$db$t/deregister",
            {},
            False,
            "deregister_table",
            "lance_catalog$db$t",
            "table_deregistered",
            0,
            id="deregister",
        ),
        # Stopped at its one table's marker, a cascade has dropped that table and not yet its namespace.
        pytest.param(
            _nested, "POST /v1/namespace/lance_catalog$db$sub/drop", _CASCADE, False, "drop_table", "lance_catalog$db$sub$t", None, 1, id="namespace-cascade"
        ),
        # A cascade into the trash has detached the whole subtree, its namespace included, before its first marker.
        pytest.param(
            _nested, "POST /v1/namespace/lance_catalog$db$sub/drop", _CASCADE, True, "drop_table", "lance_catalog$db$sub$t", None, 0, id="trashing-cascade"
        ),
        # Stopped at its one table's marker, a warehouse's delete has detached that table and not yet ended its row.
        pytest.param(
            _in_a_warehouse, "DELETE /management/v1/warehouses/wh-a?cascade=true", {}, False, "deregister_table", "wh-a$db$t", None, 1, id="warehouse-cascade"
        ),
    ],
)
def test_a_tables_lifecycle_door_that_stopped_after_its_change_is_announced_by_the_relay(
    estate: _Estate,
    request: pytest.FixtureRequest,
    arranged: Callable[[GovernedCatalog], None],
    door: str,
    body: dict[str, Any],
    kept: bool,
    operation: str,
    named: str,
    told: str | None,
    unlanded: int,
) -> None:
    """A table declared, registered, renamed, dropped or deregistered, on its own or by its namespace's cascade (into the
    trash, where the estate ``kept`` drops, or not) or its warehouse's, by a door that stopped before announcing it
    reaches lineage as the marker the door filed, and the control plane as the event the door filed, once, each under the
    id its row holds; what the door had not done yet is announced by nobody."""
    if kept:
        request.getfixturevalue("kept_by_the_trash")
    arranged(estate.catalog)
    estate.bus.sent.clear()
    method, path = door.split(" ", 1)

    status = estate.stopped(method, path, body)
    filed = {event_id: topic for event_id, topic, _ in estate.filed()}

    sent = 2 - unlanded
    assert (status, estate.judged()) == (500, (1, sent, unlanded, 0))
    ((marked, table, marker_id, _time),) = estate.markers()
    assert ((marked, table), filed.get(marker_id)) == ((operation, named), "lineage"), "the relay's marker is another one than the door filed"
    tables = [(action, event["object_name"], event["object_id"]) for action, _, event in estate.told() if event["object_type"] == "table"]
    assert len(tables) == (1 if told is not None else 0) and all(row[:2] == (told, named) for row in tables)
    assert {event_id for _, event_id, _ in estate.told()} <= set(filed), "the relay sent a control event under an id its door never filed"
    assert estate.filed() == []


@pytest.mark.parametrize(
    ("arranged", "door", "body", "table", "moved"),
    [
        pytest.param(_created, "POST /v1/table/lance_catalog$db$t/drop", {}, "lance_catalog$db$t", {"new_table_name": "m"}, id="destroying-drop"),
        pytest.param(_created, "POST /v1/table/lance_catalog$db$t/deregister", {}, "lance_catalog$db$t", {"new_table_name": "m"}, id="deregister"),
        pytest.param(
            _nested,
            "POST /v1/namespace/lance_catalog$db$sub/drop",
            {"behavior": "Cascade"},
            "lance_catalog$db$sub$t",
            {"new_namespace_id": ["lance_catalog", "db"], "new_table_name": "m"},
            id="namespace-cascade",
        ),
        pytest.param(_in_a_warehouse, "DELETE /management/v1/warehouses/wh-a?cascade=true", {}, "wh-a$db$t", {"new_table_name": "m"}, id="warehouse-cascade"),
    ],
)
def test_a_retiring_door_that_failed_before_its_change_announces_nothing_of_a_table_renamed_since(  # noqa: PLR0913 — the fixtures and the case
    estate: _Estate,
    monkeypatch: pytest.MonkeyPatch,
    arranged: Callable[[GovernedCatalog], None],
    door: str,
    body: dict[str, Any],
    table: str,
    moved: dict[str, Any],
) -> None:
    """A drop, a deregister or a cascade whose detach of a table failed left the table live, and its events intended. A
    rename since moves the table to another name, alive: once the lease has passed the relay tells nobody it was dropped
    or deregistered, and deletes what the door filed."""
    from catalog.core import native

    catalog = estate.catalog
    arranged(catalog)
    detach = native.call

    def refused(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op == "deregister_table":
            raise RuntimeError("the backend refused the detach")
        return detach(ns, op, request)

    method, path = door.split(" ", 1)
    with monkeypatch.context() as during:
        during.setattr(native, "call", refused)
        with contextlib.suppress(RuntimeError):  # the test client raises what the door raised, or is answered 500
            catalog.client.request(method, path, json=body, headers=catalog.bearer(ADMIN))
    renamed = catalog.client.post(f"/v1/table/{table}/rename", json=moved, headers=catalog.bearer(ADMIN))
    assert renamed.status_code == 200, renamed.text
    estate.bus.sent.clear()
    estate.age()

    report = estate.relay()

    retired = {"drop_table", "deregister_table", "table_dropped", "table_deregistered"}
    told = [m[:2] for m in estate.markers() if m[0] in retired] + [(action, event["object_name"]) for action, _, event in estate.told() if action in retired]
    assert (report.sent, report.judged > 0, told, estate.filed()) == (0, True, [], []), f"a table renamed alive was announced retired: {told}"
    at = [*moved.get("new_namespace_id", table.split("$")[:-1]), moved["new_table_name"]]
    described = catalog.client.post(f"/v1/table/{'$'.join(at)}/describe", json={}, headers=catalog.bearer(ADMIN))
    assert described.status_code == 200, described.text


def test_a_warehouse_delete_announces_its_end_once_with_what_it_did(estate: _Estate) -> None:
    """A warehouse's delete files its end with what it plans and ends the warehouse's row in the transaction that marks
    that end owed with what it did: one ``warehouse_deleted`` reaches the bus, under the id it filed, naming the objects the
    delete purged rather than the planned none, and nothing is left for the relay."""
    catalog = estate.catalog
    _in_a_warehouse(catalog)
    estate.bus.sent.clear()

    deleted = catalog.client.delete("/management/v1/warehouses/wh-a?cascade=true&purge_bucket=true", headers=catalog.bearer(ADMIN))

    assert deleted.status_code == 200, deleted.text
    ended = [(event_id, event["extra"]) for action, event_id, event in estate.told() if action == "warehouse_deleted"]
    assert [extra["objects_purged"] for _, extra in ended] == [deleted.json()["objects_purged"]]
    assert deleted.json()["objects_purged"] > 0
    estate.age()
    assert (estate.filed(), estate.relay().sent) == ([], 0)


def _path_of(key: str) -> str:
    """Where the object at ``key`` lives on the catalog's local control root."""
    from lakehouse.storage.objectfs import fs_and_base

    settings = get_settings()
    _fs, base = fs_and_base(settings.registry_root, settings.storage_options())
    return f"{base}/{key}"


def _stamp(key: str, at: float) -> None:
    """Stamp the object at ``key`` as the store last wrote it at ``at`` (seconds since the epoch)."""
    import os

    os.utime(_path_of(key), (at, at))


def _filed_at(estate: _Estate) -> float:
    """The store's clock the one door standing filed read as it filed, in seconds since the epoch."""
    from datetime import datetime

    stamps = {evidence["filed_at"] for _, _, evidence in estate.filed() if evidence.get("filed_at")}
    (stamp,) = stamps
    return datetime.fromisoformat(stamp).timestamp()


def _ids_filed(estate: _Estate) -> tuple[list[str], list[str]]:
    """The control event ids and the lineage marker ids standing filed."""
    filed = estate.filed()
    return [event_id for event_id, topic, _ in filed if topic == "control"], [event_id for event_id, topic, _ in filed if topic == "lineage"]


@pytest.mark.parametrize("ended", ["it-ended-after-its-detach", "its-detach-answer-was-lost", "it-answered", "its-record-was-stamped-in-the-filings-second"])
def test_a_deregister_of_a_table_a_stale_trash_record_names_is_announced_and_keeps_its_bytes(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """An undrop that ended between its register and clearing the trash record leaves a live table the trash still
    names, past its deadline. A deregister of it whose detach landed and whose process ended is announced by the relay,
    once, under the ids it filed: the record was written before the deregister filed, so it is no drop of the table
    since, and the release maintenance's audit asks for meanwhile waits for the relay without rewriting the record. One
    whose detach landed and whose answer was lost, and one that answered, end the record, so no purge takes the bytes the
    deregister keeps. A record stamped in the filing's own second counts as written since it, which loses the event."""
    from catalog.core import native
    from lakehouse.records import trash

    catalog = estate.catalog
    _created(catalog)
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()
    uuid, location = described["properties"][UUID_PROPERTY], described["location"]
    assert catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=catalog.bearer(ADMIN)).status_code == 200
    with monkeypatch.context() as during:
        during.setattr(trash, "clear", _ended)
        with contextlib.suppress(_Stopped):
            catalog.client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}, headers=catalog.bearer(ADMIN))
    settings = get_settings()
    root, so = settings.registry_root, settings.storage_options()
    stale = trash.get(root, so, uuid)
    assert stale is not None, "the undrop that ended left no record on the live table"
    trash.put(root, so, stale.model_copy(update={"expires_at": "2000-01-01T00:00:00+00:00"}))
    estate.age()
    estate.relay()
    estate.bus.sent.clear()
    detach = native.call
    stopped: BaseException = _Stopped() if ended.startswith(("it-ended", "its-record")) else RuntimeError("the detach's answer was lost")

    def detached_then_stopped(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        answer = detach(ns, op, request)
        if op == "deregister_table":
            raise stopped
        return answer

    with monkeypatch.context() as during:
        if ended != "it-answered":
            during.setattr(native, "call", detached_then_stopped)
        status: int | None = None
        with contextlib.suppress(RuntimeError, _Stopped):  # the test client raises what the door raised, or is answered 500
            status = catalog.client.post("/v1/table/lance_catalog$db$t/deregister", json={}, headers=catalog.bearer(ADMIN)).status_code
    assert status == {"it-answered": 200, "its-detach-answer-was-lost": None}.get(ended, 500)
    if ended == "it-answered":
        assert not trash.keeps(root, so, uuid), "a deregistered table is still named by a trash record, which a purge reclaims"
        assert lance.dataset(location).count_rows() == 2, "the deregister did not keep the bytes"
        return
    events, markers = _ids_filed(estate)
    if isinstance(stopped, _Stopped):  # a process that ended lifted no fence
        _lapse_the_fence_on(location)
    filed_at = _filed_at(estate)
    estate.age()
    # The record was written before the deregister filed, as the store's clock orders them.
    if trash.keeps(root, so, uuid):
        _stamp(trash.key(uuid), filed_at - 3600 if ended != "its-record-was-stamped-in-the-filings-second" else int(filed_at) + 0.1)
    if ended == "it-ended-after-its-detach":
        with open(_path_of(trash.key(uuid)), "rb") as before:
            kept = before.read()
        waited = catalog.client.post(f"/management/v1/trash/table/{uuid}/release", json={}, headers=catalog.bearer(RECLAIMER))
        assert (waited.status_code, waited.json().get("code")) == (409, 19), waited.text
        with open(_path_of(trash.key(uuid)), "rb") as after:
            assert after.read() == kept, "the release's wait for the relay rewrote the record"
    if ended == "its-detach-answer-was-lost":
        assert not trash.keeps(root, so, uuid), "a deregister whose detach landed left the stale record for the purge"

    report = estate.relay()

    told = [(action, event_id) for action, event_id, _ in estate.told()]
    sent_markers = [(operation, marker_id) for operation, _, marker_id, _ in estate.markers()]
    if ended == "its-record-was-stamped-in-the-filings-second":
        assert (report.sent, report.unlanded, told) == (0, 2, []), "a record stamped in the filing's second was ordered before it"
        return
    assert (report.sent, told, sent_markers) == (2, [("table_deregistered", events[0])], [("deregister_table", markers[0])])
    assert lance.dataset(location).count_rows() == 2


def test_a_filing_whose_evidence_the_catalog_cannot_read_exactly_is_removed_unread(estate: _Estate, caplog: pytest.LogCaptureFixture) -> None:
    """A filing whose evidence carries a field the catalog does not know (a name's ``held`` from an earlier shape) is never
    judged: read as the evidence it resembles, a deregister that never reached its live table would be announced. Within
    its lease it is not read, since a door running another version of the code may have filed it; past it the relay
    deletes it unread, sends nothing of it and says so once, and the next tick finds nothing of it."""
    import json
    from uuid import uuid4

    from catalog.services.announcement_intents import Filed, NameResolves

    catalog = estate.catalog
    _created(catalog)
    uuid = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()["properties"][UUID_PROPERTY]
    evidence = Filed(
        door="deregister_table", target=f"table:{uuid}", identity="planted", evidence=NameResolves(segments=["lance_catalog", "db", "t"], uuid=uuid)
    ).model_dump(mode="json")
    evidence["evidence"]["held"] = False
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        superuser.execute(
            "INSERT INTO rask.events_owed (event_id, topic, body, state, filing, evidence) VALUES (%s, 'control', %s, 'intended', %s, %s)",
            ("planted-event", "{}", uuid4(), json.dumps(evidence)),
        )
    estate.bus.sent.clear()
    caplog.set_level(logging.ERROR)

    young = estate.relay()

    assert (young.unreadable, young.judged, young.sent, len(estate.filed())) == (0, 0, 0, 1)
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []
    estate.age()

    report = estate.relay()

    assert (report.unreadable, report.judged, report.sent, estate.told(), estate.filed()) == (1, 0, 0, [], [])
    assert [record.getMessage() for record in caplog.records].count("event_owed_filing_unreadable") == 1
    assert estate.relay().unreadable == 0


@pytest.fixture
def kept_by_the_trash(monkeypatch: pytest.MonkeyPatch) -> None:
    """An estate whose drops the trash keeps for a week, set before the app reads its settings."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    get_settings.cache_clear()


def _lapse_the_fence_on(location: str) -> None:
    """Stamp the fence on ``location``'s claim twice the lease earlier, as a fence whose request ended that long ago."""
    from catalog.services import table_claims
    from lakehouse.records import location_claims
    from lakehouse.storage import conditional_records

    settings = get_settings()
    found = location_claims.read(table_claims.claim_store(settings), location)
    assert found is not None and found.claim.fence is not None, "the drop fenced the claim before it ended"
    fence = found.claim.fence.model_copy(update={"at": found.claim.fence.at - 2 * location_claims.LEASE})
    lapsed = found.claim.model_copy(update={"fence": fence}).model_dump(mode="json")
    conditional_records.replace_json(settings.registry_root, settings.storage_options(), location_claims.claim_key(location), record=lapsed, etag=found.etag)


@pytest.mark.parametrize("key", [None, "0b6f3f0e-5c7a-4a43-9d6e-2f1c8a9b7e13"], ids=["unkeyed", "keyed"])
@pytest.mark.parametrize(
    "ended",
    [
        "its-detach-failed-then-it-was-renamed",
        "it-ended-before-its-detach-then-it-was-renamed",
        "it-ended-after-its-detach-then-it-was-judged",
        "it-ended-after-its-detach-then-it-was-undropped",
    ],
)
def test_a_recoverable_drop_that_stopped_is_announced_only_where_it_detached_the_table(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, ended: str, key: str | None
) -> None:
    """A recoverable drop files its trash record, detaches the name, then stamps the record as detached. One whose detach
    failed, or whose process ended before it, leaves the table live, renamed since: no drop is announced, and the record
    the drop filed is taken back, so the live table is not kept in the trash (where maintenance passes it by). One whose
    process ended after the detach and before the stamp dropped the table: it is announced once, as filed, by the relay,
    before which its grants are not released, or by the undrop that restores it, which waits for the drop's fence."""
    from catalog.core import native
    from lakehouse.records import trash

    catalog = estate.catalog
    _created(catalog)
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()
    uuid, location = described["properties"][UUID_PROPERTY], described["location"]
    estate.bus.sent.clear()
    detach = native.call
    stopped = RuntimeError("the backend refused the detach") if ended.startswith("its-detach-failed") else _Stopped()

    def detach_then_stop(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op == "deregister_table":
            raise stopped
        return detach(ns, op, request)

    with monkeypatch.context() as during:
        if ended.endswith("then-it-was-renamed"):
            during.setattr(native, "call", detach_then_stop)
        else:
            during.setattr(trash, "stamp_detached", _ended)
        headers = {**catalog.bearer(ADMIN), **({"Idempotency-Key": key} if key else {})}
        with contextlib.suppress(_Stopped, RuntimeError):  # the test client raises what the door raised, or is answered 500
            catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=headers)
    settings = get_settings()
    root, so = settings.registry_root, settings.storage_options()
    events, markers = _ids_filed(estate)
    if ended.endswith("then-it-was-undropped"):
        estate.age()
        undrop = "/management/v1/table/lance_catalog$db$t/undrop"
        # The drop's filing has aged and its fence stands: the undrop's judgement of the drop cannot tell yet, so the undrop
        # acts on nothing rather than restoring a table whose drop nobody was told of.
        refused = catalog.client.post(undrop, json={}, headers=catalog.bearer(ADMIN))
        assert (refused.status_code, refused.json().get("code")) == (409, 14), f"an undrop restored a table whose drop was not yet told: {refused.text}"
        _lapse_the_fence_on(location)
        undropped = catalog.client.post(undrop, json={}, headers=catalog.bearer(ADMIN))
        assert undropped.status_code == 200, undropped.text
        told = [(action, event_id) for action, event_id, _ in estate.told() if action in {"table_dropped", "table_undropped"}]
        assert told[:1] == [("table_dropped", events[0])] and [action for action, _ in told] == ["table_dropped", "table_undropped"], told
        assert [(operation, marker_id) for operation, _, marker_id, _ in estate.markers()][:1] == [("drop_table", markers[0])]
        return
    if ended.startswith("it-ended"):
        # A process that ended lifted no fence: the table is the drop's until the fence lapses, and so is its filing.
        _lapse_the_fence_on(location)
    if ended.endswith("then-it-was-renamed"):
        renamed = catalog.client.post("/v1/table/lance_catalog$db$t/rename", json={"new_table_name": "m"}, headers=catalog.bearer(ADMIN))
        assert renamed.status_code == 200, renamed.text
    estate.age()
    release = f"/management/v1/trash/table/{uuid}/release"
    if ended.endswith("then-it-was-judged"):
        kept = trash.get(root, so, uuid)
        assert kept is not None
        trash.put(root, so, kept.model_copy(update={"expires_at": "2000-01-01T00:00:00+00:00"}))
        refused = catalog.client.post(release, json={}, headers=catalog.bearer(RECLAIMER))
        assert (refused.status_code, refused.json().get("code")) == (409, 19), f"a drop's grants were released before the drop was announced: {refused.text}"
        assert "announcements on the object are not sent yet" in refused.json().get("detail", ""), refused.text

    report = estate.relay()

    dropped = [event_id for action, event_id, _ in estate.told() if action == "table_dropped"]
    sent_markers = [(table, marker_id) for operation, table, marker_id, _ in estate.markers() if operation == "drop_table"]
    if ended.endswith("then-it-was-renamed"):
        assert (report.sent, dropped, sent_markers) == (0, [], []), "a drop that never detached its table is announced"
        moved = catalog.client.post("/v1/table/lance_catalog$db$m/describe", json={}, headers=catalog.bearer(ADMIN))
        assert moved.status_code == 200, moved.text
        assert not trash.keeps(root, so, uuid), "the live table is still kept in the trash"
    else:
        assert (report.sent, dropped, sent_markers) == (2, events, [("lance_catalog$db$t", markers[0])])
        kept = trash.get(root, so, uuid)
        assert kept is not None and kept.detached, "the relay leaves the dropped table's record unstamped"
        released = catalog.client.post(release, json={}, headers=catalog.bearer(RECLAIMER))
        assert released.status_code == 200, released.text
    assert estate.relay().judged == 0


@pytest.mark.parametrize(
    "lost", ["its-record-before-its-stamp", "its-record-while-its-detach-was-in-flight", "its-fence-to-another-drop", "its-fence-before-its-detach-returned"]
)
def test_a_recoverable_drop_that_stalled_past_its_fence_acts_only_while_it_holds_it(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """A drop acts on its trash record or the table's registration only while its fence stands. One whose detach returned
    while it held the fence files its record again where the relay withdrew it, so the dropped table stays undroppable.
    One that lost its fence to another drop does not detach, and touches no record: the other drop's stands. One whose
    detach returned after the fence lapsed, the relay having told the drop and an undrop restored the table meanwhile,
    files nothing: the live table is kept by no trash record, and the drop and the undrop are each told once."""
    from catalog.core import native
    from catalog.services import table_claims
    from lakehouse.records import location_claims, trash
    from lakehouse.storage import conditional_records

    catalog = estate.catalog
    _created(catalog)
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()
    uuid, location = described["properties"][UUID_PROPERTY], described["location"]
    estate.bus.sent.clear()
    settings = get_settings()
    root, so = settings.registry_root, settings.storage_options()
    detach, filed, deleted = native.call, trash.put, trash.delete_record
    other: list[trash.TrashRecord] = []
    theirs: list[trash.TrashRecord] = []

    def withdrawn_then_detached(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op == "deregister_table":
            trash.clear(root, so, uuid)
        return detach(ns, op, request)

    def withdrawn_by_the_relay_then_detached(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op == "deregister_table":
            # The detach is in flight past the lease: the relay judges the drop while the table still resolves.
            _lapse_the_fence_on(location)
            estate.age()
            estate.relay()
            assert not trash.keeps(root, so, uuid), "the relay did not withdraw the record of a table that still resolved"
        return detach(ns, op, request)

    def detached_then_returned_late(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        answer = detach(ns, op, request)
        if op == "deregister_table":
            _lapse_the_fence_on(location)
            estate.age()
            estate.relay()
            restored = catalog.client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}, headers=catalog.bearer(ADMIN))
            assert restored.status_code == 200, restored.text
        return answer

    def filed_then_fenced_by_another(control_root: str, options: Any, record: trash.TrashRecord) -> None:  # noqa: ANN401 — StorageOptions
        filed(control_root, options, record)
        found = location_claims.read(table_claims.claim_store(settings), record.location)
        assert found is not None and found.claim.fence is not None
        taken = found.claim.model_copy(update={"fence": found.claim.fence.model_copy(update={"token": "f" * 32})}).model_dump(mode="json")
        conditional_records.replace_json(root, so, location_claims.claim_key(record.location), record=taken, etag=found.etag)
        other.append(record.model_copy(update={"drop": "f" * 32}))
        theirs.append(other[0])

    def deleted_after_another_drop_filed(control_root: str, options: Any, key: str) -> bool:  # noqa: ANN401 — StorageOptions
        # The other drop's record lands between a read of the record and its delete.
        if other and key == trash.key(uuid):
            filed(control_root, options, other.pop())
        return deleted(control_root, options, key)

    with monkeypatch.context() as during:
        if lost == "its-record-before-its-stamp":
            during.setattr(native, "call", withdrawn_then_detached)
        elif lost == "its-record-while-its-detach-was-in-flight":
            during.setattr(native, "call", withdrawn_by_the_relay_then_detached)
        elif lost == "its-fence-to-another-drop":
            during.setattr(trash, "put", filed_then_fenced_by_another)
            during.setattr(trash, "delete_record", deleted_after_another_drop_filed)
        else:
            during.setattr(native, "call", detached_then_returned_late)
        dropped = catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=catalog.bearer(ADMIN))

    told = [action for action, _, _ in estate.told() if action in {"table_dropped", "table_undropped"}]
    if lost in {"its-record-before-its-stamp", "its-record-while-its-detach-was-in-flight"}:
        assert dropped.status_code == 200, dropped.text
        kept = trash.get(root, so, uuid)
        assert kept is not None and kept.detached, "the dropped table was left with no trash record"
        assert told == ["table_dropped"], told
        undropped = catalog.client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}, headers=catalog.bearer(ADMIN))
        assert undropped.status_code == 200, undropped.text
    elif lost == "its-fence-to-another-drop":
        assert (dropped.status_code, dropped.json().get("code")) == (409, 14), dropped.text
        if other:  # this drop opened no window between a read and a delete: the other drop files its record now
            filed(root, so, other.pop())
        estate.age()
        estate.relay()
        stands = conditional_records.read_json(root, so, trash.key(uuid))
        assert stands is not None and stands[0] == theirs[0].stored(), "a drop that lost its fence removed the record another drop filed"
        assert told == []
    else:
        assert (dropped.status_code, dropped.json().get("code")) == (409, 14), dropped.text
        assert not trash.keeps(root, so, uuid), "a drop whose fence lapsed filed a record on the table an undrop restored"
        assert told == ["table_dropped", "table_undropped"], told
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN))
    assert described.status_code == 200, described.text


@pytest.mark.parametrize(("limit", "ticks"), [pytest.param(200, 1, id="one-tick"), pytest.param(1, 2, id="a-tick-per-filing")])
def test_the_relay_judges_every_filing_behind_one_it_cannot_judge_and_measures_it(  # noqa: PLR0913 — the fixtures and the case
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, limit: int, ticks: int
) -> None:
    """A filing whose judgement raises (here a drop whose trash record is no record) is left intended, said once, and
    counted left; the filing behind it is judged in the same tick, or in the next, which resumes past the filing the tick
    before looked at. What is left past its lease is measured as the age of the oldest event standing intended."""
    from lakehouse.records import trash
    from lakehouse.storage.objectfs import fs_and_base

    catalog = estate.catalog
    settings = get_settings()
    root, so = settings.registry_root, settings.storage_options()
    uuids = []
    for name in ("t", "u"):
        made = catalog.client.post(
            f"/v1/table/lance_catalog$db${name}/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
        )
        assert made.status_code == 200, made.text
        described = catalog.client.post(f"/v1/table/lance_catalog$db${name}/describe", json={}, headers=catalog.bearer(ADMIN)).json()
        uuids.append(described["properties"][UUID_PROPERTY])
        with monkeypatch.context() as during:
            during.setattr(trash, "stamp_detached", _ended)
            with contextlib.suppress(_Stopped):
                catalog.client.post(f"/v1/table/lance_catalog$db${name}/drop", headers=catalog.bearer(ADMIN))
        _lapse_the_fence_on(described["location"])
        if name == "t":
            first = {event_id for event_id, _, _ in estate.filed()}
    newest = [event_id for event_id, topic, _ in estate.filed() if topic == "control" and event_id not in first]
    fs, base = fs_and_base(root, so)
    with fs.open_output_stream(f"{base}/{trash.key(uuids[0])}") as planted:
        planted.write(b"not a trash record")
    estate.age()
    estate.bus.sent.clear()
    monkeypatch.setattr(announcing, "FILINGS_PER_PASS", limit)
    caplog.set_level(logging.ERROR)

    reports = [estate.relay() for _ in range(ticks)]

    totals = (sum(r.judged for r in reports), sum(r.sent for r in reports), sum(r.left for r in reports))
    assert totals == (1, 2, 1), totals
    assert [event_id for action, event_id, _ in estate.told() if action == "table_dropped"] == newest
    kept = trash.get(root, so, uuids[1])
    assert kept is not None and kept.detached
    assert [record.getMessage() for record in caplog.records].count("event_owed_filing_unjudged") == 1
    backlog = reports[-1].backlog
    assert backlog is not None and backlog.oldest_intended_seconds >= announcement_intents.LEASE.total_seconds(), backlog


def test_a_pass_an_outage_stops_reports_what_it_judged_before_it(kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two revokes stopped after their change leave two filings past their lease; the store does not answer the second
    judgement: the tick reports the first judged and sent and itself interrupted, and the next tick judges the second."""
    from lance_namespace import ServiceUnavailableError

    from lakehouse.governed import fga_ids

    catalog = estate.catalog
    catalog.store.write((catalog.person("dave"), "member", "project:acme"))
    _revoke(estate, monkeypatch, stopped_at="send")
    with monkeypatch.context() as during:
        during.setattr(Filing, "send", _ended)
        body = {"user": "dex~dave", "relation": "member"}
        catalog.client.request("DELETE", "/management/v1/projects/acme/members", json=body, headers=catalog.bearer(ADMIN))
    estate.age()
    landed, judgements = announcing.Announcer.landed, []

    async def second_unanswered(self: Any, evidence: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — Announcer.landed's own
        judgements.append(1)
        if len(judgements) == 2:
            raise ServiceUnavailableError("the store did not answer")
        return await landed(self, evidence, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(announcing.Announcer, "landed", second_unanswered)
        interrupted = estate.relay()

    assert (interrupted.judged, interrupted.sent, interrupted.interrupted) == (1, 1, True)
    assert (estate.relay().judged, sorted(event["extra"]["subject"] for _, _, event in estate.told())) == (
        1,
        sorted([catalog.person(MEMBER), fga_ids.user_object("dex~dave")]),
    )


def test_a_namespace_undrop_that_stopped_after_restoring_a_table_is_announced_by_the_relay(kept_by_the_trash: None, estate: _Estate) -> None:
    """A namespace's undrop restores each table its cascade trashed, and lineage has to hear of each: a restored table
    nobody announced is a live table its feed never names again. The door files the markers before it rebuilds anything,
    so one that stops at a table's marker leaves the relay to send it, and to tell the control plane of the undrop."""
    catalog = estate.catalog
    _nested(catalog)
    dropped = catalog.client.post("/v1/namespace/lance_catalog$db$sub/drop", json={"behavior": "Cascade"}, headers=catalog.bearer(ADMIN))
    assert dropped.status_code == 200, dropped.text
    estate.bus.sent.clear()

    status = estate.stopped("POST", "/management/v1/namespace/lance_catalog$db$sub/undrop", {})
    _events, markers = _ids_filed(estate)

    assert (status, estate.judged()) == (500, (1, 2, 0, 0))
    ((operation, table, marker_id, _time),) = estate.markers()
    assert (operation, table, marker_id) == ("register_table", "lance_catalog$db$sub$t", markers[0])
    ((action, _id, event),) = estate.told()
    assert (action, event["object_name"], event["object_id"]) == ("namespace_undropped", "lance_catalog$db$sub", f"namespace:{event['object_uuid']}")
