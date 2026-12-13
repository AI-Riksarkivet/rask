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
import shutil
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import lance
import psycopg
import pyarrow as pa
import pytest
from announcement_filings import age_filings
from lance_namespace import DeregisterTableRequest, NamespaceNotEmptyError, RegisterTableRequest, connect
from pydantic import BaseModel
from sqlalchemy import exc as sa_exc

from catalog.api import announcing, events_relay, owed_steps, table_create
from catalog.api.announcing import Filing
from catalog.core.config import get_settings
from catalog.services import announcement_intents
from catalog.services.owed_control import OwedControlEmitter
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.events.control_events import CONTROL_TOPIC
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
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

    def settle_owed_steps(self) -> owed_steps.OwedStepsTick:
        """One tick of the catalog settling the steps stopped requests left owed, on the catalog's own loop."""
        from catalog import main
        from catalog.api.ticks import Tick

        portal = self.catalog.client.portal
        assert portal is not None, "the catalog's lifespan is not running"
        return portal.call(owed_steps.tick, Tick(main.app, get_settings()))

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

    def standing(self) -> dict[str, str]:
        """Each event a door left unsent, intended or owed with its change: its id and its lane."""
        with psycopg.connect(self.database.url, autocommit=True) as superuser:
            return dict(superuser.execute("SELECT event_id, topic FROM rask.events_owed WHERE state IN ('intended', 'owed')").fetchall())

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


def _nothing(catalog: GovernedCatalog) -> None:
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


def _labelled(catalog: GovernedCatalog) -> None:
    """acme's warehouse ``wh-a`` holding ``wh-a$db$t``, and acme's marker label ``pii`` for tables."""
    _in_a_warehouse(catalog)
    body = {"name": "pii", "scope": ["table"], "kind": "marker"}
    made = catalog.client.post("/management/v1/projects/acme/labels/define", json=body, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text


def _row_door_reads(catalog: GovernedCatalog, door: str) -> object:
    """What the row a row-backed ``door`` changes holds now, read through the catalog's own doors."""
    match door:
        case "table-protection" | "namespace-protection":
            kind, name = ("table", "lance_catalog$db$t") if door == "table-protection" else ("namespace", "lance_catalog$db")
            return catalog.client.get(f"/management/v1/{kind}/{name}/protection", headers=catalog.bearer(ADMIN)).json()["protected"]
        case "label-set":
            return catalog.client.post("/management/v1/table/wh-a$db$t/labels/describe", headers=catalog.bearer(ADMIN)).json()["labels"]
        case _:
            return [d["name"] for d in catalog.client.get("/management/v1/projects/acme/labels", headers=catalog.bearer(ADMIN)).json()]


@pytest.mark.parametrize(
    ("arranged", "door", "request_line", "body", "object_id", "action", "after"),
    [
        pytest.param(
            _created,
            "table-protection",
            "POST /management/v1/table/lance_catalog$db$t/protection",
            {"protected": True},
            ("table", "lance_catalog$db$t"),
            "table_protected",
            True,
            id="a-table-protection",
        ),
        pytest.param(
            _declared,
            "namespace-protection",
            "POST /management/v1/namespace/lance_catalog$db/protection",
            {"protected": True},
            ("namespace", "lance_catalog$db"),
            "namespace_protected",
            True,
            id="a-namespace-protection",
        ),
        pytest.param(
            _labelled,
            "label-set",
            "POST /management/v1/table/wh-a$db$t/labels/set",
            {"name": "pii"},
            ("table", "wh-a$db$t"),
            "table_labelled",
            {"pii": None},
            id="a-label-attached",
        ),
        pytest.param(
            _labelled,
            "label-define",
            "POST /management/v1/projects/acme/labels/define",
            {"name": "gold", "scope": ["table"], "kind": "marker"},
            None,
            "label_defined",
            ["gold", "pii"],
            id="a-label-defined",
        ),
        pytest.param(
            _labelled,
            "label-delete",
            "POST /management/v1/projects/acme/labels/pii/delete",
            {},
            None,
            "label_deleted",
            [],
            id="a-label-deleted",
        ),
    ],
)
def test_a_door_whose_change_is_a_row_stopped_after_it_landed_is_announced_by_the_relay(  # noqa: PLR0913 — the fixtures and the case
    estate: _Estate,
    monkeypatch: pytest.MonkeyPatch,
    arranged: Callable[[GovernedCatalog], None],
    door: str,
    request_line: str,
    body: dict[str, Any],
    object_id: tuple[str, str] | None,
    action: str,
    after: object,
) -> None:
    """A protection, a label's attachment and a label's definition are rows of the catalog's database, so each one's event
    is owed in the transaction that writes it (ADR 0230 §7): a door stopped once that transaction committed has made its
    change, and the relay sends its event once, under the id the door owed it with, naming the object as the door named it."""
    catalog = estate.catalog
    arranged(catalog)
    named = None if object_id is None else (f"{object_id[0]}:{catalog.uuid(object_id[0], object_id[1], ADMIN)}", object_id[1])
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        before = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()}
    estate.bus.sent.clear()
    method, path = request_line.split(" ", 1)
    with monkeypatch.context() as during:
        during.setattr(OwedControlEmitter, "send", _ended)
        status = catalog.client.request(method, path, json=body, headers=catalog.bearer(ADMIN)).status_code
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        owed = {event_id for (event_id,) in superuser.execute("SELECT event_id FROM rask.events_owed").fetchall()} - before

    report = estate.relay()

    assert (status, len(owed), report.sent) == (500, 1, 1), "the change's event was owed by no row, so the relay had nothing to send"
    ((told_action, event_id, event),) = estate.told()
    assert (told_action, event_id) == (action, *owed)
    if named is not None:
        assert (event["object_id"], event["object_name"]) == named
    assert (_row_door_reads(catalog, door), estate.relay().sent) == (after, 0)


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
    filed = estate.standing()
    # A step the stopped door still owes on the table's row is the catalog's to settle first, as its timer does.
    for table_uuid in seeding.owed_tables(estate.database.url):
        _age_the_step_of(estate, table_uuid)
    estate.settle_owed_steps()

    sent = 2 - unlanded
    assert (status, estate.judged()) == (500, (1, sent, unlanded, 0))
    ((marked, table, marker_id, _time),) = estate.markers()
    assert ((marked, table), filed.get(marker_id)) == ((operation, named), "lineage"), "the relay's marker is another one than the door filed"
    tables = [(action, event["object_name"], event["object_id"]) for action, _, event in estate.told() if event["object_type"] == "table"]
    assert len(tables) == (1 if told is not None else 0) and all(row[:2] == (told, named) for row in tables)
    assert {event_id for _, event_id, _ in estate.told()} <= set(filed), "the relay sent a control event under an id its door never filed"
    assert estate.filed() == []


def _stopped_at_the_child_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door stops once its namespace stands, before it names the namespace its parent's child."""
    monkeypatch.setattr(fga_writes, "name_child", _ended)


def _stopped_at_its_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door stops once its change landed, where it would mark its event owed."""
    monkeypatch.setattr(Filing, "send", _ended)


def _stopped_before_its_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door stops once it filed its event, before it writes the table."""
    monkeypatch.setattr(table_create, "_write_the_table", _ended)


def _only_declared(catalog: GovernedCatalog) -> None:
    """``lance_catalog$db$t`` declared, holding no version."""
    made = catalog.client.post("/v1/table/lance_catalog$db$t/declare", json={}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text


def _written_by_another(catalog: GovernedCatalog) -> list[str]:
    """Another request's create writes the declared ``lance_catalog$db$t``, inside the stopped door's lease; what it
    announces itself."""
    _created(catalog)
    return ["table_created"]


def _tagged(catalog: GovernedCatalog) -> None:
    """``lance_catalog$db$t`` with its tag ``ready`` on version 1."""
    _created(catalog)
    made = catalog.client.post("/v1/table/lance_catalog$db$t/tags/create", json={"tag": "ready", "version": 1}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text


def _written_twice(catalog: GovernedCatalog) -> None:
    """``lance_catalog$db$t`` at version 2."""
    _created(catalog)
    inserted = catalog.client.post(
        "/v1/table/lance_catalog$db$t/insert", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    assert inserted.status_code == 200, inserted.text


def _nothing_more(catalog: GovernedCatalog) -> list[str]:
    del catalog
    return []


def _tag_made_again(catalog: GovernedCatalog) -> list[str]:
    """Another request creates the tag ``ready`` again, inside the stopped door's lease; what it announces itself."""
    made = catalog.client.post("/v1/table/lance_catalog$db$t/tags/create", json={"tag": "ready", "version": 1}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    return ["table_tag_created"]


def _tag_moved(catalog: GovernedCatalog) -> list[str]:
    """Another request moves the tag ``ready`` to version 2, inside the stopped door's lease; what it announces itself."""
    moved = catalog.client.post("/v1/table/lance_catalog$db$t/tags/update", json={"tag": "ready", "version": 2}, headers=catalog.bearer(ADMIN))
    assert moved.status_code == 200, moved.text
    return ["table_tag_updated"]


def _location_of_t(catalog: GovernedCatalog) -> str:
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={"vend_credentials": False}, headers=catalog.bearer(ADMIN))
    assert described.status_code == 200, described.text
    return str(described.json()["location"])


def _purged(catalog: GovernedCatalog) -> list[str]:
    """``lance_catalog$db$t`` dropped by the estate's owner destroying it, and its bytes then gone from the store as the
    purge takes them, inside the stopped door's lease; what the drop announces itself."""
    location = _location_of_t(catalog)
    with catalog.holding((catalog.person(ADMIN), "owner", catalog.ESTATE)):
        dropped = catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": "true"}, headers=catalog.bearer(ADMIN))
    assert dropped.status_code == 200, dropped.text
    shutil.rmtree(location.removeprefix("file://"))
    return ["table_dropped"]


def _first_version_cleaned(catalog: GovernedCatalog) -> list[str]:
    """``lance_catalog$db$t`` written again and its first version cleaned up, inside the stopped door's lease; an insert
    is told on no control event."""
    inserted = catalog.client.post(
        "/v1/table/lance_catalog$db$t/insert", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    assert inserted.status_code == 200, inserted.text
    lance.dataset(_location_of_t(catalog)).cleanup_old_versions(older_than=timedelta(0), retain_versions=1)
    return []


def _branched(catalog: GovernedCatalog) -> None:
    """``lance_catalog$db$t`` with its branch ``work``."""
    _created(catalog)
    made = catalog.client.post("/v1/table/lance_catalog$db$t/branches/create", json={"name": "work"}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text


def _unidentified(catalog: GovernedCatalog) -> None:
    """``lance_catalog$db$lost``, a ``__manifest`` row at a location no table's row holds, which alice deregisters as the
    estate's owner ([[LH-534]])."""
    connect("dir", {"root": get_settings().root}).register_table(RegisterTableRequest(id=["lance_catalog", "db", "lost"], location="held"))
    catalog.store.write((catalog.person(ADMIN), "owner", catalog.ESTATE))


@pytest.mark.parametrize(
    ("arranged", "door", "body", "stop", "told", "named", "then"),
    [
        pytest.param(
            _nothing,
            "POST /v1/namespace/lance_catalog$db$sub/create",
            {},
            _stopped_at_the_child_edge,
            "namespace_created",
            "lance_catalog$db$sub",
            _nothing_more,
            id="namespace-create",
        ),
        pytest.param(
            _nothing,
            "POST /v1/table/lance_catalog$db$t/create",
            ROWS,
            _stopped_at_its_send,
            "table_created",
            "lance_catalog$db$t",
            _nothing_more,
            id="table-create",
        ),
        pytest.param(
            _created,
            "POST /v1/table/lance_catalog$db$t/tags/create",
            {"tag": "ready", "version": 1},
            _stopped_at_its_send,
            "table_tag_created",
            "lance_catalog$db$t",
            _nothing_more,
            id="tag-create",
        ),
        pytest.param(
            _tagged,
            "POST /v1/table/lance_catalog$db$t/tags/update",
            {"tag": "ready", "version": 1},
            _stopped_at_its_send,
            "table_tag_updated",
            "lance_catalog$db$t",
            _nothing_more,
            id="tag-update",
        ),
        pytest.param(
            _tagged,
            "POST /v1/table/lance_catalog$db$t/tags/delete",
            {"tag": "ready"},
            _stopped_at_its_send,
            "table_tag_deleted",
            "lance_catalog$db$t",
            _nothing_more,
            id="tag-delete",
        ),
        pytest.param(
            _created,
            "POST /v1/table/lance_catalog$db$t/branches/create",
            {"name": "work"},
            _stopped_at_its_send,
            "table_branch_created",
            "lance_catalog$db$t",
            _nothing_more,
            id="branch-create",
        ),
        pytest.param(
            _branched,
            "POST /v1/table/lance_catalog$db$t/branches/delete",
            {"name": "work"},
            _stopped_at_its_send,
            "table_branch_deleted",
            "lance_catalog$db$t",
            _nothing_more,
            id="branch-delete",
        ),
        pytest.param(
            _unidentified,
            "POST /v1/table/lance_catalog$db$lost/deregister",
            {},
            _stopped_at_its_send,
            "table_deregistered",
            "lance_catalog$db$lost",
            _nothing_more,
            id="unidentified-deregister",
        ),
        pytest.param(
            _written_twice,
            "POST /v1/table/lance_catalog$db$t/tags/create",
            {"tag": "ready", "version": 1},
            _stopped_at_its_send,
            "table_tag_created",
            "lance_catalog$db$t",
            _tag_moved,
            id="tag-create-moved-since",
        ),
        pytest.param(
            _tagged,
            "POST /v1/table/lance_catalog$db$t/tags/delete",
            {"tag": "ready"},
            _stopped_at_its_send,
            "table_tag_deleted",
            "lance_catalog$db$t",
            _tag_made_again,
            id="tag-delete-made-again-since",
        ),
        pytest.param(
            _only_declared,
            "POST /v1/table/lance_catalog$db$t/create?mode=exist_ok",
            ROWS,
            _stopped_before_its_write,
            None,
            "lance_catalog$db$t",
            _written_by_another,
            id="create-of-a-declared-table-another-wrote-since",
        ),
        pytest.param(
            _created,
            "POST /v1/table/lance_catalog$db$t/tags/create",
            {"tag": "ready", "version": 1},
            _stopped_at_its_send,
            None,
            "lance_catalog$db$t",
            _purged,
            id="tag-create-of-a-table-destroyed-since",
        ),
        pytest.param(
            _nothing,
            "POST /v1/table/lance_catalog$db$t/create",
            ROWS,
            _stopped_at_its_send,
            None,
            "lance_catalog$db$t",
            _first_version_cleaned,
            id="table-create-whose-first-version-was-cleaned-since",
        ),
    ],
)
def test_a_door_whose_change_is_on_the_store_stopped_after_it_landed_is_ended_and_announced_by_the_relay(  # noqa: PLR0913 — the fixtures and the case
    estate: _Estate,
    monkeypatch: pytest.MonkeyPatch,
    arranged: Callable[[GovernedCatalog], None],
    door: str,
    body: dict[str, Any] | bytes,
    stop: Callable[[pytest.MonkeyPatch], None],
    told: str | None,
    named: str,
    then: Callable[[GovernedCatalog], list[str]],
) -> None:
    """A door whose change is on the store (a namespace or a table written, a tag or a branch written, moved or deleted, a
    table no row identifies detached) files its event before the change, so one that stopped once the change landed is
    announced by the relay once its lease passed, under the id it filed, and once only. A namespace create stopped before
    naming its namespace its parent's child is ended by the relay first: the namespace is its parent's child, so whoever
    holds a rung beneath sees the parent, before anyone is told it was created. A tag's create stays landed through
    another request's move of the tag, and its delete through another request's create of the name again, each inside
    the lease: a tag is judged by the incarnation Lance stamps it with. A create of a table only declared, stopped before
    it wrote, is told by nobody once another request wrote the table: the first version is that request's, and so is
    the ``table_created``."""
    arranged(estate.catalog)
    estate.bus.sent.clear()
    method, path = door.split(" ", 1)
    catalog = estate.catalog
    with monkeypatch.context() as during:
        stop(during)
        if isinstance(body, bytes):
            sent = catalog.client.request(method, path, content=body, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE})
        else:
            sent = catalog.client.request(method, path, json=body, headers=catalog.bearer(ADMIN))
        status = sent.status_code
    filed = estate.standing()
    since = then(catalog)
    estate.age()

    judged = estate.judged()
    events = [(action, event["object_name"], event_id) for action, event_id, event in estate.told()]
    landed = told is not None
    assert (status, judged, estate.judged()) == (500, (1, int(landed), int(not landed), 0), (0, 0, 0, 0))
    assert [(action, name) for action, name, _ in events] == [*((action, named) for action in since), *([(told, named)] if landed else [])]
    assert not landed or events[-1][2] in filed
    if told == "namespace_created":
        described = catalog.client.post(f"/v1/namespace/{named}/describe", json={}, headers=catalog.bearer(ADMIN)).json()
        standing = fga_ids.namespace_object(described["properties"][UUID_PROPERTY])
        assert [held for held in catalog.store.tuples() if held[1] == "child" and held[0] == standing], "the namespace is no child of its parent"


def test_a_filing_whose_tables_bucket_is_gone_stands_and_the_relay_judges_the_filings_after_it(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, moto_url: str
) -> None:
    """A table's location the store does not answer at says nothing of another's: a tag's create stopped after it tagged
    a table in warehouse ``wh-a``, whose bucket is then deleted (the store answers ``NoSuchBucket``, not an absent
    table), stands through every pass, neither told nor deleted, and a create stopped after it on the estate's own root
    is told on the first."""
    import boto3

    catalog = estate.catalog
    s3 = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="moto", aws_secret_access_key="moto")  # noqa: TID251 — a test removing moto's bucket
    before = {bucket["Name"] for bucket in s3.list_buckets()["Buckets"]}
    _in_a_warehouse(catalog)
    [bucket] = {bucket["Name"] for bucket in s3.list_buckets()["Buckets"]} - before
    estate.bus.sent.clear()
    with monkeypatch.context() as during:
        _stopped_at_its_send(during)
        stopped = [
            catalog.client.post("/v1/table/wh-a$db$t/tags/create", json={"tag": "ready", "version": 1}, headers=catalog.bearer(ADMIN)).status_code,
            catalog.client.post(
                "/v1/table/lance_catalog$db$t/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
            ).status_code,
        ]
    older = {event_id for event_id, _, evidence in estate.filed() if "wh-a" in str(evidence)}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for held in page.get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=held["Key"])
    s3.delete_bucket(Bucket=bucket)
    estate.age()

    passes = [estate.judged(), estate.judged()]
    told = [(action, event["object_name"]) for action, _, event in estate.told()]
    assert (stopped, passes, told, {event_id for event_id, _, _ in estate.filed()}) == (
        [500, 500],
        [(1, 1, 0, 1), (0, 0, 0, 1)],
        [("table_created", "lance_catalog$db$t")],
        older,
    )
    assert older, "the create in wh-a filed nothing"


def test_a_deregister_whose_revoke_failed_has_told_lineage_before_it_answers(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The detach is told to lineage before the owner's grants are revoked: a revoke OpenFGA did not answer ends the
    request, and the feed then already reads the table as detached rather than live until the relay's lease passes. The
    control event the door had yet to send stays filed for the relay."""
    from lance_namespace import ServiceUnavailableError

    from catalog.api.authz import object_grants

    async def unanswered(*_args: object, **_kwargs: object) -> None:
        raise ServiceUnavailableError("authorization service did not answer")

    _created(estate.catalog)
    estate.bus.sent.clear()
    with monkeypatch.context() as during:
        during.setattr(object_grants, "revoke_ownership", unanswered)
        status = estate.catalog.client.post("/v1/table/lance_catalog$db$t/deregister", headers=estate.catalog.bearer(ADMIN)).status_code

    assert status == 503
    assert [(operation, table) for operation, table, _id, _time in estate.markers()] == [("deregister_table", "lance_catalog$db$t")]
    assert (estate.told(), list(estate.standing().values())) == ([], ["control"])


def test_a_registration_stopped_before_its_admission_was_recorded_is_announced_by_nobody(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A registration whose process ended once it had filed its announcements and before its row recorded the dataset
    admitted is the catalog's to undo, though its name resolves: the relay leaves its filings while the step is owed, the
    timer detaches it, and nothing announces a table that was never governed."""
    from catalog.services.tables import registering

    _written_outside(estate.catalog)
    estate.bus.sent.clear()
    with monkeypatch.context() as during:
        during.setattr(registering, "record_the_admission", _ended)
        status = estate.catalog.client.post(
            "/v1/table/lance_catalog$db$t/register", json={"location": "outside/t"}, headers=estate.catalog.bearer(ADMIN)
        ).status_code
    estate.age()
    (owed,) = seeding.owed_tables(estate.database.url)
    _age_the_step_of(estate, owed)

    waited = estate.relay()
    settled = estate.settle_owed_steps()
    judged = estate.relay()

    assert (status, waited.left, settled.settled, judged.sent, estate.told(), estate.markers(), estate.filed()) == (500, 1, 1, 0, [], [], [])
    described = estate.catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=estate.catalog.bearer(ADMIN))
    assert described.status_code == 404, described.text


@pytest.mark.parametrize(
    ("arranged", "door", "body", "table", "moved"),
    [
        pytest.param(_created, "POST /v1/table/lance_catalog$db$t/deregister", {}, "lance_catalog$db$t", {"new_table_name": "m"}, id="deregister"),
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
    """A deregister or a warehouse's delete whose detach of a table failed left the table live, and its events intended.
    A rename since moves the table to another name, alive: once the lease has passed the relay tells nobody it was
    deregistered, and deletes what the door filed."""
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


def _ids_filed(estate: _Estate) -> tuple[list[str], list[str]]:
    """The control event ids and the lineage marker ids standing filed."""
    filed = estate.filed()
    return [event_id for event_id, topic, _ in filed if topic == "control"], [event_id for event_id, topic, _ in filed if topic == "lineage"]


def test_a_deregister_of_a_table_an_unfinished_undrop_restored_keeps_its_bytes_out_of_the_trash(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An undrop that ended between its registration and its row's deletion leaves a live table whose row still says
    dropped. A deregister of it whose process ended right after its detach leaves no row for the catalog to settle as a
    table still in the trash, so no purge takes the bytes the deregister keeps, and the relay announces the deregister
    once, under the ids it filed."""
    from catalog.core import native
    from catalog.services import trashing

    catalog = estate.catalog
    _created(catalog)
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()
    uuid, location = described["properties"][UUID_PROPERTY], described["location"]
    assert catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=catalog.bearer(ADMIN)).status_code == 200
    with monkeypatch.context() as during:
        during.setattr(trashing, "confirm_undrop", _ended)
        catalog.client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}, headers=catalog.bearer(ADMIN))
    assert (seeding.read_trash(estate.database.url, uuid) or {}).get("owed_step") == "undrop", "the undrop that ended left no step owed on the live table"
    estate.age()
    estate.relay()
    estate.bus.sent.clear()
    detach = native.call

    def detached_then_stopped(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        answer = detach(ns, op, request)
        if op == "deregister_table":
            raise _Stopped
        return answer

    with monkeypatch.context() as during:
        during.setattr(native, "call", detached_then_stopped)
        status = catalog.client.post("/v1/table/lance_catalog$db$t/deregister", json={}, headers=catalog.bearer(ADMIN)).status_code
    events, markers = _ids_filed(estate)
    _age_the_step_of(estate, uuid)
    seeding.age_trash(estate.database.url, uuid, by=timedelta(hours=1))
    estate.age()

    estate.settle_owed_steps()
    report = estate.relay()

    assert (status, seeding.read_trash(estate.database.url, uuid)) == (500, None), "a deregistered table is still in the trash, which a purge reclaims"
    told = [(action, event_id) for action, event_id, _ in estate.told()]
    sent_markers = [(operation, marker_id) for operation, _, marker_id, _ in estate.markers()]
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


def _age_the_step_of(estate: _Estate, table_uuid: str) -> None:
    """Move the step a stopped door left owed on ``table_uuid``'s row twice the lease earlier, as one whose request
    ended that long ago, for the catalog's timer to settle."""
    from catalog.services.request_lease import LEASE

    seeding.age_table_step(estate.database.url, table_uuid, by=2 * LEASE)


class _CutDrop(BaseModel):
    """A drop whose process ended at its cut: what it answered, its table, what it filed and the row it left."""

    status: int
    uuid: str
    location: str
    events: list[str]
    markers: list[str]
    marked: dict[str, Any] | None


def _cut_drop(estate: _Estate, monkeypatch: pytest.MonkeyPatch, *, before_its_mark: bool, purge: bool) -> _CutDrop:
    """Drop `lance_catalog$db$t` in a process that ends before the mark's transaction commits, or at the row's removal
    after it; every filing it left is aged past the relay's lease."""
    from catalog.core import native
    from catalog.services import trashing

    catalog = estate.catalog
    _created(catalog)
    described = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN)).json()
    uuid, location = described["properties"][UUID_PROPERTY], described["location"]
    estate.bus.sent.clear()
    removal = native.call

    def stopped_at_the_removal(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op in {"deregister_table", "drop_table"}:
            raise _Stopped
        return removal(ns, op, request)

    # Purging inside the estate's recovery window is its warehouse owner's, which alice is for this drop alone.
    with monkeypatch.context() as during, catalog.holding((catalog.person(ADMIN), "owner", catalog.ESTATE)):
        if before_its_mark:
            during.setattr(trashing, "mark_dropped", _ended)
        else:
            during.setattr(native, "call", stopped_at_the_removal)
        status = catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": str(purge).lower()}, headers=catalog.bearer(ADMIN)).status_code
    filed = estate.standing()
    events, markers = ([event_id for event_id, topic in filed.items() if topic == lane] for lane in ("control", "lineage"))
    marked = seeding.read_trash(estate.database.url, uuid)
    estate.age()
    return _CutDrop(status=status, uuid=uuid, location=location, events=events, markers=markers, marked=marked)


def test_a_drop_cut_before_its_mark_commits_leaves_nothing(kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mark on the table's row is the drop. A drop whose process ended before the mark's transaction committed
    dropped nothing: no row keeps the table, nobody is told, and the table lives on, renamed since."""
    catalog = estate.catalog
    cut = _cut_drop(estate, monkeypatch, before_its_mark=True, purge=False)

    settled, report = estate.settle_owed_steps(), estate.relay()

    announced = (estate.told(), estate.markers())
    renamed = catalog.client.post("/v1/table/lance_catalog$db$t/rename", json={"new_table_name": "m"}, headers=catalog.bearer(ADMIN))
    assert (cut.status, cut.marked, settled.settled, report.sent, announced) == (500, None, 0, 0, ([], []))
    assert (seeding.read_trash(estate.database.url, cut.uuid), renamed.status_code) == (None, 200), renamed.text


@pytest.mark.parametrize("purge", [False, True], ids=["recoverable", "destroying"])
def test_a_drop_cut_after_its_mark_commits_is_completed_by_the_catalog(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, purge: bool
) -> None:
    """A drop whose process ended after its mark committed, the table still registered, is completed by the catalog on
    its own: the table is detached, the drop is announced once under the ids its door filed, and a recoverable one is
    undropped like any other."""
    catalog = estate.catalog
    cut = _cut_drop(estate, monkeypatch, before_its_mark=False, purge=purge)
    assert cut.status == 500 and cut.marked is not None and (cut.marked["owed_step"], cut.marked["residue"]) == ("drop", purge)
    seeding.age_trash(estate.database.url, cut.uuid, by=timedelta(hours=1))

    settled = estate.settle_owed_steps()

    report = estate.relay()
    gone = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=catalog.bearer(ADMIN))
    kept = seeding.read_trash(estate.database.url, cut.uuid)
    assert (settled.settled, gone.status_code, kept is not None and kept["owed_step"]) == (1, 404, None)
    told = [(action, event_id) for action, event_id, _ in estate.told()]
    sent_markers = [(operation, marker_id) for operation, _, marker_id, _ in estate.markers()]
    assert (report.sent, told, sent_markers) == (2, [("table_dropped", cut.events[0])], [("drop_table", cut.markers[0])])
    undropped = catalog.client.post("/management/v1/table/lance_catalog$db$t/undrop", json={}, headers=catalog.bearer(ADMIN))
    assert undropped.status_code == (409 if purge else 200), undropped.text
    assert estate.relay().judged == 0


async def _refused_as_not_empty(_ctx: object, _record: object, *, database: object) -> bool:  # noqa: ARG001 — _take_the_step's own signature
    """The backend's refusal of a namespace's drop, as the tick meets it while the namespace still held a table."""
    raise NamespaceNotEmptyError("the namespace holds a table")


def _gone_before_its_turn(detach: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
    """``detach``, with the table's name removed from ``__manifest`` by another hand first, as a request landing between
    the tick's listing and its detach removes it."""

    async def detached_by_another(ns: Any, *args: Any, table: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — detach_unidentified_table's own
        connect("dir", {"root": get_settings().root}).deregister_table(DeregisterTableRequest(id=table.segments))
        return await detach(ns, *args, table=table, **kwargs)

    return detached_by_another


class _Owed(BaseModel):
    """A step a stopped request left owed, as a test seeds it, and what one tick of the catalog leaves of it."""

    kind: Literal["table", "namespace"] = "table"
    step: str = "drop"
    residue: bool = False
    #: Whether the namespace `lance_catalog$db` still holds its table `t` when the tick runs, and whether that table's
    #: own drop is owed by a request still within its lease.
    holds_a_table: bool = True
    table_owed_a_drop: bool = False
    #: What a destroyed table's place holds: a declaration's marker alone, or nothing.
    marker: bool = False
    #: Whether the table the tick lists in the namespace is gone by the time the tick resolves it.
    listed_went: bool = False
    #: Whether the namespace also holds `ghost`, a table ``__manifest`` lists whose row is gone, so no uuid identifies it,
    #: and whether its name goes by another hand between the tick's listing and its detach.
    unidentified: bool = False
    ghost_went: bool = False
    #: The row's owed step after the tick (``None`` with ``row_ended`` for a row the tick deleted), whether the
    #: namespace still stands, and each control event the tick announced.
    left_owed: str | None = None
    row_ended: bool = False
    namespace_stands: bool = True
    told: list[str] = []


@pytest.mark.parametrize(
    "owed",
    [
        pytest.param(_Owed(step="undrop"), id="an-undrop-that-registered-nothing-is-withdrawn"),
        pytest.param(_Owed(step="release"), id="a-release-is-withdrawn-for-the-next-to-finish"),
        pytest.param(_Owed(residue=True, marker=True, row_ended=True), id="a-destroyed-table-whose-place-holds-only-its-marker-is-ended"),
        pytest.param(_Owed(residue=True), id="a-destroyed-table-whose-place-is-empty-is-left-for-the-purge"),
        pytest.param(_Owed(kind="namespace", holds_a_table=False, namespace_stands=False), id="a-namespaces-drop-is-completed"),
        pytest.param(
            _Owed(kind="namespace", holds_a_table=False, unidentified=True, namespace_stands=False, told=["table_deregistered"]),
            id="a-namespaces-drop-detaches-and-announces-a-table-no-uuid-identifies",
        ),
        pytest.param(
            _Owed(kind="namespace", holds_a_table=False, unidentified=True, ghost_went=True, namespace_stands=False),
            id="a-namespaces-drop-announces-no-table-whose-name-went-before-its-detach",
        ),
        pytest.param(_Owed(kind="namespace", table_owed_a_drop=True, left_owed="drop"), id="a-namespace-holding-only-what-is-owed-a-drop-waits"),
        pytest.param(_Owed(kind="namespace", holds_a_table=False, listed_went=True, left_owed="drop"), id="a-namespace-whose-listed-table-went-since-waits"),
        pytest.param(_Owed(kind="namespace", row_ended=True, told=["namespace_undropped"]), id="a-namespace-holding-a-table-no-drop-marked-is-put-back"),
    ],
)
def test_the_catalog_settles_each_step_a_stopped_request_left_owed(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, owed: _Owed
) -> None:
    """Past the lease a claimed step is the catalog's. An undrop whose table resolves nowhere and a release are
    withdrawn, their object left in the trash as it was. A destroyed table whose place holds no byte is ended, since no
    purge takes a place holding only a declaration's marker, and one whose place the destroy emptied stays for the
    purge. A namespace's drop is completed once the namespace is empty, a table no uuid identifies detached and announced
    by name first, and waits while all it holds is owed a drop of its own or went since it was listed. It is withdrawn
    and announced as an undrop where a table no drop marked stands in it, which the backend would refuse the drop for
    for good."""
    catalog = estate.catalog
    _created(catalog)
    headers = catalog.bearer(ADMIN)
    namespace = catalog.client.post("/v1/namespace/lance_catalog$db/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    table = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    now = datetime.now(UTC)
    week: dict[str, Any] = {"dropped_at": now, "deadline": now + timedelta(days=7)}
    if not owed.holds_a_table:
        with catalog.holding((catalog.person(ADMIN), "owner", catalog.ESTATE)):
            assert catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": "true"}, headers=headers).status_code == 200
    if owed.table_owed_a_drop:
        seeding.put_trash(estate.database.url, table, name="lance_catalog$db$t", owed_step="drop", owed_by="a-running-request", owed_since=now, **week)
    if owed.unidentified:
        made = catalog.client.post("/v1/table/lance_catalog$db$ghost/create", content=ROWS, headers={**headers, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert made.status_code == 200, made.text
        ghost = catalog.client.post("/v1/table/lance_catalog$db$ghost/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
        seeding.end_trash(estate.database.url, ghost)
    if owed.kind == "namespace":
        subject, name, location = namespace, "lance_catalog$db", None
    else:
        subject, name, location = str(uuid4()), "lance_catalog$db$gone", f"{get_settings().root}/db/gone.lance"
    if owed.marker and location is not None:
        Path(location).mkdir(parents=True)
        (Path(location) / ".lance-reserved").touch()
    if owed.listed_went:
        monkeypatch.setattr(owed_steps, "collect_descendants", lambda ns, segments: [("table", ["lance_catalog", "db", "t"])])
        monkeypatch.setattr(owed_steps, "_take_the_step", _refused_as_not_empty)
    if owed.ghost_went:
        monkeypatch.setattr(owed_steps, "detach_unidentified_table", _gone_before_its_turn(owed_steps.detach_unidentified_table))
    stopped: dict[str, Any] = {"owed_step": owed.step, "owed_by": "a-request-that-stopped", "owed_since": now - timedelta(hours=1)}
    seeding.put_trash(estate.database.url, subject, name=name, kind=owed.kind, location=location, residue=owed.residue, **week, **stopped)
    estate.bus.sent.clear()

    settled = estate.settle_owed_steps()

    row = seeding.read_trash(estate.database.url, subject)
    stands = catalog.client.post("/v1/namespace/lance_catalog$db/describe", json={}, headers=headers).status_code == 200
    assert settled.failed == 0
    assert (row is None, row and row["owed_step"], stands) == (owed.row_ended, None if owed.row_ended else owed.left_owed, owed.namespace_stands)
    assert [action for action, _, _ in estate.told()] == owed.told
    if owed.unidentified:
        detached = [event["object_name"] for action, _, event in estate.told() if action == "table_deregistered"]
        gone = catalog.client.post("/v1/table/lance_catalog$db$ghost/describe", json={}, headers=headers).status_code
        assert (detached, gone, estate.filed()) == ([] if owed.ghost_went else ["lance_catalog$db$ghost"], 404, [])


def _stopped_at_the_detach(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door's process ends at its first detach of a table by name, once what precedes it committed."""
    from catalog.core import native

    removal = native.call

    def stopped(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        if op == "deregister_table":
            raise _Stopped
        return removal(ns, op, request)

    monkeypatch.setattr(native, "call", stopped)


@pytest.mark.parametrize(
    ("cut", "relay_first", "status", "filed", "told"),
    [
        pytest.param("after-its-mark", False, 500, 1, 1, id="cut-after-its-mark-the-catalog-detaching-first"),
        pytest.param("after-its-mark", True, 500, 1, 1, id="cut-after-its-mark-the-relay-judging-first"),
        pytest.param("at-its-mark", False, 409, 0, 0, id="refused-at-its-mark"),
    ],
)
def test_a_cascade_tells_a_table_no_uuid_identifies_once_whoever_detaches_it(  # noqa: PLR0913 — the fixtures and the case
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, cut: str, relay_first: bool, status: int, filed: int, told: int
) -> None:
    """A recoverable cascade files the ``table_deregistered`` of each table no uuid identifies before its mark, and
    detaches those tables after it. One whose process ended after the mark leaves the detach to the catalog, which files
    the event as the door did, so the door's row is that event: told once, whichever of the catalog's timer and the
    relay comes first. One refused at its mark detached nothing and withdraws what it filed, so no later detach of the
    table by another door is told a second time in its name."""
    catalog = estate.catalog
    headers = catalog.bearer(ADMIN)
    _created(catalog)
    made = catalog.client.post("/v1/table/lance_catalog$db$ghost/create", content=ROWS, headers={**headers, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    uuids = {
        name: catalog.client.post(f"/v1/table/lance_catalog$db${name}/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
        for name in ("t", "ghost")
    }
    namespace = catalog.client.post("/v1/namespace/lance_catalog$db/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    seeding.end_trash(estate.database.url, uuids["ghost"])
    estate.bus.sent.clear()

    with monkeypatch.context() as during:
        if cut == "at-its-mark":
            seeding.owe_table_step(estate.database.url, uuids["t"], step="rename", by=uuid4().hex)
        else:
            _stopped_at_the_detach(during)
        answered = catalog.client.post("/v1/namespace/lance_catalog$db/drop", json=_CASCADE, headers=headers).status_code
    ghost = ["lance_catalog", "db", "ghost"]
    left = [row for _, _, row in estate.filed() if row["evidence"].get("segments") == ghost]
    estate.age()
    if cut == "after-its-mark":
        for uuid in (namespace, uuids["t"]):
            seeding.age_trash(estate.database.url, uuid, by=timedelta(hours=1))
    if relay_first:
        estate.relay()
    estate.settle_owed_steps()
    estate.relay()

    deregistered = [event["object_name"] for action, _, event in estate.told() if action == "table_deregistered"]
    assert (answered, len(left), deregistered) == (status, filed, ["lance_catalog$db$ghost"] * told)


def test_a_cascade_refused_after_its_mark_leaves_its_drop_to_the_catalog_and_tells_what_it_marked(
    kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark is a recoverable cascade's drop. A table no uuid identifies whose name another table took between the
    listing and its detach refuses the cascade after the mark: answered 409 as a drop the catalog completes, so what the
    cascade filed stands, and the tables the mark dropped are told by the relay."""
    from catalog.services import namespace_subtrees

    catalog = estate.catalog
    headers = catalog.bearer(ADMIN)
    _created(catalog)
    made = catalog.client.post("/v1/table/lance_catalog$db$ghost/create", content=ROWS, headers={**headers, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    ghost = catalog.client.post("/v1/table/lance_catalog$db$ghost/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    table = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    seeding.end_trash(estate.database.url, ghost)
    detach = namespace_subtrees.detach_unidentified_table

    async def taken_before_its_turn(ns: Any, *args: Any, table: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — detach_unidentified_table's own
        backend = connect("dir", {"root": get_settings().root})
        backend.deregister_table(DeregisterTableRequest(id=table.segments))
        backend.register_table(RegisterTableRequest(id=table.segments, location="elsewhere"))
        return await detach(ns, *args, table=table, **kwargs)

    monkeypatch.setattr(namespace_subtrees, "detach_unidentified_table", taken_before_its_turn)
    estate.bus.sent.clear()

    answered = catalog.client.post("/v1/namespace/lance_catalog$db/drop", json=_CASCADE, headers=headers)
    marked = seeding.read_trash(estate.database.url, table)
    estate.age()
    estate.relay()

    dropped = [name for operation, name, _, _ in estate.markers() if operation == "drop_table"]
    assert (answered.status_code, answered.json()["code"], marked and marked["owed_step"]) == (409, 14, "drop"), answered.text
    assert dropped == ["lance_catalog$db$t"]


def test_a_deregister_stopped_after_its_hold_is_told_once_the_catalog_completes_it(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The estate admin's deregister of a table no uuid identifies holds its location on a row owing the step before it
    detaches the name. Its process ending between the two leaves the detach to the catalog, so the relay judging the
    door's filing first leaves it standing, and tells the table once the catalog has detached it."""
    from catalog.services.request_lease import LEASE

    catalog = estate.catalog
    _unidentified(catalog)
    estate.bus.sent.clear()
    with monkeypatch.context() as during:
        _stopped_at_the_detach(during)
        answered = catalog.client.post("/v1/table/lance_catalog$db$lost/deregister", json={}, headers=catalog.bearer(ADMIN)).status_code
    with psycopg.connect(estate.database.url, autocommit=True) as superuser:
        held = [str(uuid) for (uuid,) in superuser.execute("SELECT object_uuid FROM rask.governed_objects WHERE owed_step = 'deregister'").fetchall()]
    estate.age()
    for uuid in held:
        seeding.age_table_step(estate.database.url, uuid, by=2 * LEASE)

    first = estate.relay()
    settled = estate.settle_owed_steps()
    estate.relay()

    deregistered = [event["object_name"] for action, _, event in estate.told() if action == "table_deregistered"]
    assert (answered, len(held), first.sent, settled.failed, deregistered) == (500, 1, 0, 0, ["lance_catalog$db$lost"])


@pytest.mark.parametrize("door", ["table", "namespace"])
def test_a_drop_that_ran_past_its_lease_detaches_nothing_by_name(kept_by_the_trash: None, estate: _Estate, monkeypatch: pytest.MonkeyPatch, door: str) -> None:
    """A detach is a write the backend takes by name, and past the lease the catalog settles the drop and the name may
    name another object. A drop that has run its lease out by the time it reaches its detach therefore detaches
    nothing: it answers 409, its table stays registered under the mark (every door answers it 409 where a detached name
    answers 404), and the catalog completes the drop. The drop happened, so the table door's resend under the same key is
    answered the drop's success rather than run again on a table no longer there."""
    from catalog.services.tables import retirement

    catalog = estate.catalog
    _created(catalog)
    headers = catalog.bearer(ADMIN)
    keyed = {**headers, "Idempotency-Key": str(uuid4())}
    uuid = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=headers).json()["properties"][UUID_PROPERTY]
    monkeypatch.setattr(retirement, "STEP_HELD", timedelta(0))

    if door == "table":
        dropped = catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=keyed)
    else:
        dropped = catalog.client.post("/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"}, headers=headers)

    marked = seeding.read_trash(estate.database.url, uuid)
    stands = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=headers).status_code
    assert (dropped.status_code, dropped.json()["code"], stands) == (409, 14, 409), dropped.text
    assert marked is not None and marked["owed_step"] == "drop"
    settled = estate.settle_owed_steps()
    gone = catalog.client.post("/v1/table/lance_catalog$db$t/describe", json={}, headers=headers).status_code
    assert (settled.failed, gone) == (0, 404)
    if door == "table":
        resent = catalog.client.post("/v1/table/lance_catalog$db$t/drop", headers=keyed)
        assert (resent.status_code, resent.json().get("transaction_id")) == (200, f"lance_catalog$db$t${uuid}"), resent.text


@pytest.mark.parametrize(("limit", "ticks"), [pytest.param(200, 1, id="one-tick"), pytest.param(1, 2, id="a-tick-per-filing")])
def test_the_relay_judges_every_filing_behind_one_it_cannot_judge_and_measures_it(  # noqa: PLR0913 — the fixtures and the case
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, limit: int, ticks: int
) -> None:
    """A filing whose judgement raises (here the first of two deregisters, each stopped after its detach and settled
    by the catalog's timer) is left intended, said once, and counted left; the filing behind it is judged in the same
    tick, or in the next, which resumes past the filing the tick before looked at. What is left past its lease is
    measured as the age of the oldest event standing intended."""
    from catalog.core import native

    catalog = estate.catalog
    detach = native.call

    def detached_then_stopped(ns: Any, op: str, request: object) -> object:  # noqa: ANN401 — a LanceNamespace
        answer = detach(ns, op, request)
        if op == "deregister_table":
            raise _Stopped
        return answer

    uuids = []
    first: set[str] = set()
    for name in ("t", "u"):
        made = catalog.client.post(
            f"/v1/table/lance_catalog$db${name}/create", content=ROWS, headers={**catalog.bearer(ADMIN), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
        )
        assert made.status_code == 200, made.text
        described = catalog.client.post(f"/v1/table/lance_catalog$db${name}/describe", json={}, headers=catalog.bearer(ADMIN)).json()
        uuids.append(described["properties"][UUID_PROPERTY])
        with monkeypatch.context() as during:
            during.setattr(native, "call", detached_then_stopped)
            catalog.client.post(f"/v1/table/lance_catalog$db${name}/deregister", json={}, headers=catalog.bearer(ADMIN))
        _age_the_step_of(estate, uuids[-1])
        if name == "t":
            first = set(estate.standing())
    newest = [event_id for event_id, topic, _ in estate.filed() if topic == "control" and event_id not in first]
    assert estate.settle_owed_steps().settled == 2
    landed = announcing.Announcer.landed

    async def unjudgeable_first(self: Any, evidence: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — Announcer.landed's own
        if getattr(evidence, "uuid", None) == uuids[0]:
            raise ValueError("the evidence of the first deregister cannot be judged")
        return await landed(self, evidence, **kwargs)

    monkeypatch.setattr(announcing.Announcer, "landed", unjudgeable_first)
    estate.age()
    estate.bus.sent.clear()
    monkeypatch.setattr(announcing, "FILINGS_PER_PASS", limit)
    caplog.set_level(logging.ERROR)

    reports = [estate.relay() for _ in range(ticks)]

    totals = (sum(r.judged for r in reports), sum(r.sent for r in reports), sum(r.left for r in reports))
    assert totals == (1, 2, 1), totals
    assert [event_id for action, event_id, _ in estate.told() if action == "table_deregistered"] == newest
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
