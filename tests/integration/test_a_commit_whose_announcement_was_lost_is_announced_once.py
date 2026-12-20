"""A committed version whose announcement was lost is announced within one reconcile tick, exactly once ([[LH-497]]).

The catalog announces a write after its commit, as a row it owes the bus written in one transaction with the commit's
provenance (ADR 0230 §7, ADR 0231), so a commit has both or neither. The reconcile judges a version announced by that
provenance, the catalog's own rows, and reads no other service's table. A version with no provenance (a process that died between its commit and the row,
staged by stopping the door's announcement) is announced by the tick under the run id derived from the commit, the event
id the commit's row would hold, by that row's state: written owed and sent, audited once, its provenance recorded with
it. A version whose row the catalog wrote is announced already, whatever the bus did with it since: one still owed is the
relay's, one the bus refused for good is the refused events door's, and the tick neither counts nor audits either. What a
follower reads is the catalog's own commit feed (``GET /management/v1/commit-events``), each commit once.

A re-announcement is signed only for the author the catalog recorded authorizing the commit ([[LH-550]]), the caller its
door authenticated, so it names the author the write's own announcement would name. A version committed past every door
names whoever its writer stamped as ``rask.author``, and can carry the transaction uuid of a commit the catalog did record
(measured on pylance 13.0.0, ``LanceDataset.commit`` keeps the uuid its transaction is given). The record names the
version its commit landed at, so the catalog recorded nobody for this one: it is counted unauthored, which pages, and
announced for nobody. So is a write through a door whose author record the store refused once it landed, logged at ERROR
and counted, and a version whose transaction cannot be read, which the format lets a manifest carry
(``lance_docs/lance/format/table/transaction.md`` § Inline Transaction Sections) and no catalog commit leaves.

A registered table's versions before its register were committed past every door, so none is the catalog's to announce or
count, whatever ``rask.author`` it carries: the register's own marker is its announcement, and only a commit made through
the catalog after the register is looked for. Here the history is a stock create, an append naming another estate's person
and an append on a branch, each of which would be counted unauthored or announced if it were looked for.

Driven over real sockets against the real catalog app on a real ``dir`` namespace and its database. The catalog
authenticates every caller, alice through the loopback Dex, as a deployment's does. What stands in is the bus
(:class:`CatalogBus`), which keeps every publish it took and refuses every one while it is away, the paging counters, recorded
by doubles of their instruments, and three faults, each injected for one step: a door that stops after its commit, the
store refusing one author record, and one version's transaction reading as none.
"""

import json
import logging
import os
import shutil
import struct
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
from lance.fragment import write_fragments
from lance.namespace import DirectoryNamespace
from lance_namespace import DescribeTableRequest, DescribeTableResponse, InternalError, PermissionDeniedError

from catalog.services.owed_publisher import Delivery, OwedPublisher
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.lancekit import manifest_wire
from lakehouse.lancekit.listing_floor import FLOOR_KEY
from lakehouse.lancekit.manifest_names import committed_version
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.integration.live_catalog import CatalogBus, catalog_bus, catalog_tick, live_catalog
from tests.postgres_server import PostgresDatabase
from tests.traces import trace_id_of


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_TOPIC: Final = "lineage.events.v1"
#: The catalog authenticates alice through the loopback Dex as this principal.
_ALICE: Final = "dex~alice"
#: The caller's own trace, as W3C Trace Context's example writes one.
_TRACE: Final = "4bf92f3577b34da6a3ce929d0e0e4736"
_TRACED: Final = {"traceparent": f"00-{_TRACE}-00f067aa0ba902b7-01"}


@contextmanager
def _stopped_after_its_commit(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """While the block runs, a door's process stops after its commit: neither its event nor its provenance is written."""

    async def stopped(self: OwedPublisher, *args: object) -> Delivery:
        return Delivery(owing=False)

    with monkeypatch.context() as stopping:
        stopping.setattr(OwedPublisher, "owe", stopped)
        yield


def _env(dex_issuer: Any, *, reconcile_period: str = "86400") -> dict[str, str]:  # noqa: ANN401 — the root conftest's DexIssuer
    """A catalog alice is signed in to, looking for a version at once (no grace)."""
    return {
        "LANCE_COMMIT_RECONCILE_GRACE_SECONDS": "0",
        # The reconciler runs, so doors file their commits; its own timer claims one window at the start and no other.
        "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": reconcile_period,
        # The relay of events owed, ticked here, sends what is owed at once.
        "LANCE_EVENTS_RELAY_GRACE_SECONDS": "0",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": json.dumps({"local": "dex"}),
    }


def _rows(start: int, stop: int) -> bytes:
    table = pa.table({"id": pa.array(range(start, stop), pa.int64())})
    return encode_arrow_stream(table)


def _follow(client: httpx.Client) -> list[dict[str, Any]]:
    """Walk the commit feed the way a pipeline does: from the last cursor until a page brings nothing new."""
    seen: list[dict[str, Any]] = []
    cursor = 0
    for _ in range(20):
        page = client.get("/management/v1/commit-events", params={"since": cursor}).json()
        seen += page["events"]
        if not page["events"] and page["cursor"] == cursor:
            return seen
        cursor = page["cursor"]
    raise AssertionError(f"the walk did not settle: {seen}")


def _commits(served: list[dict[str, Any]], table: str) -> list[tuple[str, str, str, str | None]]:
    """``(table, operation, version, author)`` of each served event announcing a write of ``table``."""
    found = []
    for entry in served:
        event: Mapping[str, Any] = entry["event"]["data"]
        for output in event.get("outputs") or []:
            if output["name"] == table:
                facets = event["run"]["facets"]
                author = (facets.get("rask_author") or {}).get("sub")
                found.append((output["name"], facets["rask_lance"]["operation"], output["facets"]["version"]["datasetVersion"], author))
    return found


def _aged(location: str, by: timedelta) -> None:
    """Stamp every manifest of the table at ``location`` ``by`` older on the store, as a store lists a version committed
    that long ago."""
    then = (datetime.now(UTC) - by).timestamp()
    for manifest in (Path(location.removeprefix("file://")) / "_versions").iterdir():
        os.utime(manifest, (then, then))


def _stamped_behind(location: str, version: int, behind: timedelta) -> None:
    """Write ``version``'s manifest again stamped ``behind`` its commit time, every other byte kept: what a writer whose
    clock runs that far behind commits (the time is the writer's own, ``Manifest.timestamp``, field 7). The edit keeps the
    seconds' varint at its length, so no offset in the file moves."""
    versions = Path(location.removeprefix("file://")) / "_versions"
    manifest = next(path for path in versions.iterdir() if committed_version(path.name) == version)
    data = bytearray(manifest.read_bytes())
    (offset,) = struct.unpack_from("<Q", data, len(data) - 16)
    at, end = offset + 4, offset + 4 + struct.unpack_from("<I", data, offset)[0]
    while at < end:
        number, value, after = manifest_wire.next_field(bytes(data[:end]), at)
        if number == 7 and isinstance(value, bytes):
            inner = after - len(value)
            seconds_at = inner + 1
            seconds, seconds_end = manifest_wire.read_varint(bytes(data), seconds_at)
            moved = manifest_wire.encode_varint(seconds - int(behind.total_seconds()))
            assert len(moved) == seconds_end - seconds_at, "the moved stamp changes the manifest's length"
            data[seconds_at:seconds_end] = moved
            manifest.write_bytes(bytes(data))
            return
        at = after
    raise AssertionError(f"version {version}'s manifest records no commit time")


class _Counter:
    """The paging counter's instrument, recording what it is handed."""

    def __init__(self) -> None:
        self.added: list[tuple[int, Mapping[str, str] | None]] = []

    def add(self, amount: int, attributes: Mapping[str, str] | None = None) -> None:
        self.added.append((amount, attributes))


def _failing(described: list[str], error: Exception) -> Callable[[DirectoryNamespace, DescribeTableRequest], DescribeTableResponse]:
    """A describe that raises ``error`` for ``described`` and answers every other name as the store does."""
    real_describe = DirectoryNamespace.describe_table

    def describe(ns: DirectoryNamespace, request: DescribeTableRequest) -> DescribeTableResponse:
        if list(request.id or []) == described:
            raise error
        return real_describe(ns, request)

    return describe


def test_a_lost_announcement_is_announced_after_one_tick_exactly_once(  # noqa: PLR0915 — one flow through every case the tick meets
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile, events_relay
    from catalog.services import commit_authors, commit_rows

    counted, unrecorded = _Counter(), _Counter()
    monkeypatch.setattr(commit_reconcile, "_reannounced", counted)
    monkeypatch.setattr(commit_authors, "_unrecorded", unrecorded)
    alice = {"Authorization": f"Bearer {dex_issuer.mint('alice', connector='local', audience='lance-catalog')}"}
    bus = catalog_bus(monkeypatch)
    with (
        live_catalog(tmp_path / "catalog", monkeypatch, **_env(dex_issuer)) as catalog_url,
        httpx.Client(base_url=catalog_url, headers=alice, timeout=60) as catalog,
    ):

        def reconcile() -> commit_reconcile.CommitReconcileTick:
            return catalog_tick(catalog_url, commit_reconcile.tick)

        def on_t() -> list[Any]:
            return [sent for sent in bus.sent if sent.topic == _TOPIC and "run" in sent.event and sent.event["outputs"][0]["name"] == "lance_catalog$db$t"]

        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        # Each write's door stops after its commit, so neither its announcement nor its provenance is written. Each is
        # made in the caller's own trace, which its commit records as `rask.traceparent` (ADR 0209).
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW | _TRACED).status_code == 200
            assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(3, 5), headers=_ARROW | _TRACED).status_code == 200
            # A delete commits detached and is finalized by the catalog, where the create and the insert commit through Lance.
            assert catalog.post("/v1/table/lance_catalog$db$t/delete", json={"predicate": "id = 0"}, headers=_TRACED).status_code == 200
        # A table only declared holds no version: nothing to announce, and nothing the tick cannot read.
        assert catalog.post("/v1/table/lance_catalog$db$declared/declare", json={}).status_code == 200
        assert (on_t(), _commits(_follow(catalog), "lance_catalog$db$t")) == ([], [])

        # The table described while the store does not answer: the tick announces nothing, counts the failure and logs its
        # cause, and never reads an unanswered describe as a table that is not there. A table its warehouse's
        # deactivation quarantines (the resolver's PermissionDenied) is no live table: the tick neither announces it nor
        # counts it as a read it could not make.
        real_describe = DirectoryNamespace.describe_table
        outage = InternalError('IO { source: Generic { store: "S3", source: RetryError { inner: Status { status: 503 } } } }')
        unannounced: list[commit_reconcile.CommitReconcileTick] = []
        # What the timer's own first window logged at the catalog's start is not this step's.
        caplog.clear()
        for error, events in ((outage, ["commit_reconcile_table_unreadable"]), (PermissionDeniedError("warehouse 'wh' is deactivated"), [])):
            monkeypatch.setattr(DirectoryNamespace, "describe_table", _failing(["lance_catalog", "db", "t"], error))
            with caplog.at_level(logging.ERROR, logger="catalog.api.commit_reconcile"):
                unannounced.append(reconcile())
            monkeypatch.setattr(DirectoryNamespace, "describe_table", real_describe)
            logged = [
                (record.getMessage(), "503" in str(getattr(record, "error", ""))) for record in caplog.records if record.name == "catalog.api.commit_reconcile"
            ]
            assert logged == [(event, True) for event in events], logged
            caplog.clear()
        assert [(tick.skipped, tick.reannounced, tick.unreadable) for tick in unannounced] == [(False, 0, 1), (False, 0, 0)], unannounced

        # A retained version the store fails to open once: the tick keeps the ref's mark, and skips nothing for it.
        real_checkout = lance.LanceDataset.checkout_version

        def unreadable_once(dataset: lance.LanceDataset, version: int | str | tuple[str | None, int | None]) -> lance.LanceDataset:
            if version == 1 and str(dataset.uri).endswith(location_of_t):
                monkeypatch.setattr(lance.LanceDataset, "checkout_version", real_checkout)
                raise OSError("the store did not answer")
            return real_checkout(dataset, version)

        location_of_t = str(catalog.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["location"]).rstrip("/").rsplit("/", 1)[-1]
        monkeypatch.setattr(lance.LanceDataset, "checkout_version", unreadable_once)
        blocked = reconcile()
        assert (blocked.reannounced, blocked.unreadable) == (0, 1), blocked

        with caplog.at_level(logging.INFO, logger="lance.audit"):
            tick = reconcile()
        assert tick.reannounced == 3, tick
        audited = [getattr(record, "audit.version") for record in caplog.records if getattr(record, "audit.action", None) == "commit_version_announced"]
        caplog.clear()
        # Each lost announcement is written owed and published, in the trace of the request whose commit it announces, not
        # the tick's own; the relay has nothing more to send.
        catalog_tick(catalog_url, events_relay.tick)
        assert (sorted(Counter(sent.message_id for sent in on_t()).values()), sorted(audited)) == ([1, 1, 1], [1, 2, 3])
        assert [trace_id_of(sent.envelope.get("traceparent") or "") for sent in on_t()] == [_TRACE] * 3
        assert _commits(_follow(catalog), "lance_catalog$db$t") == [
            ("lance_catalog$db$t", "create_table", "1", _ALICE),
            ("lance_catalog$db$t", "insert", "2", _ALICE),
            ("lance_catalog$db$t", "delete", "3", _ALICE),
        ]

        # The tick that then finds them recorded announces none again; one whose delete of the authors the database refuses
        # forgets none of them and moves no mark, in one transaction, so the next tick reads them again.
        real_forget = commit_rows.forget_authors

        async def refused(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the delete's own arguments
            raise InternalError("the catalog's database refused the delete")

        monkeypatch.setattr(commit_rows, "forget_authors", refused)
        again = reconcile()
        monkeypatch.setattr(commit_rows, "forget_authors", real_forget)
        assert (again.reannounced, again.unreadable) == (0, 1), again
        uuid_of_t = catalog.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["properties"][UUID_PROPERTY]
        second = lance.dataset(catalog.post("/v1/table/lance_catalog$db$t/describe", json={"vend_credentials": False}).json()["location"]).read_transaction(2)
        assert second is not None

        def recorded_second() -> str | None:
            record = seeding.commit_author(catalog_database.url, uuid_of_t, transaction_uuid=second.uuid, version=2)
            return record["author"] if record is not None else None

        assert (seeding.commit_marks(catalog_database.url, uuid_of_t), recorded_second()) == ({}, _ALICE)
        assert len(_commits(_follow(catalog), "lance_catalog$db$t")) == 3

        # A write through a door whose author record the database refuses, its announcement lost too: the write lands,
        # and the miss is logged at ERROR and counted.
        real_record = commit_rows.record_author

        async def unrecorded_author(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — the record's own arguments
            raise InternalError("the catalog's database refused the write")

        monkeypatch.setattr(commit_rows, "record_author", unrecorded_author)
        with caplog.at_level(logging.ERROR, logger="catalog.services.commit_authors"), _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(5, 6), headers=_ARROW).status_code == 200
        monkeypatch.setattr(commit_rows, "record_author", real_record)
        missed = [(record.levelno, record.getMessage()) for record in caplog.records if record.name == "catalog.services.commit_authors"]
        assert missed == [(logging.ERROR, "commit_author_unrecorded")]

        # A write through a door, announced, then two versions committed straight to the store, past every door: one
        # carries the write's transaction uuid and stamps another estate's person, and the write's record names the
        # version it landed at; the other's transaction cannot be read, which no catalog commit leaves.
        assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(6, 7), headers=_ARROW).status_code == 200
        location = catalog.post("/v1/table/lance_catalog$db$t/describe", json={"vend_credentials": False}).json()["location"]
        written = lance.dataset(location)
        reused = written.read_transaction(written.version)
        assert reused is not None
        planned = write_fragments(pa.table({"id": pa.array([7], pa.int64())}), location, return_transaction=True, data_storage_version="2.2")
        stamped = replace(planned, read_version=written.version, uuid=reused.uuid, transaction_properties={"rask.author": "dex~mallory"})
        forged = lance.LanceDataset.commit(location, stamped)
        carried = forged.read_transaction(forged.version)
        assert carried is not None and carried.uuid == reused.uuid
        unreadable = lance.write_dataset(pa.table({"id": pa.array([8], pa.int64())}), location, mode="append").version
        real_read = lance.LanceDataset.read_transaction

        def unreadable_transaction(dataset: lance.LanceDataset, version: int) -> Any:  # noqa: ANN401 — a lance Transaction
            if version == unreadable and str(dataset.uri).rstrip("/").endswith(location_of_t):
                return None
            return real_read(dataset, version)

        monkeypatch.setattr(lance.LanceDataset, "read_transaction", unreadable_transaction)
        past_every_door = reconcile()
        monkeypatch.setattr(lance.LanceDataset, "read_transaction", real_read)
        assert (past_every_door.reannounced, past_every_door.unauthored) == (0, 3), past_every_door
        assert recorded_second() is None
        assert _commits(_follow(catalog), "lance_catalog$db$t") == [
            ("lance_catalog$db$t", "create_table", "1", _ALICE),
            ("lance_catalog$db$t", "insert", "2", _ALICE),
            ("lance_catalog$db$t", "delete", "3", _ALICE),
            ("lance_catalog$db$t", "insert", "5", _ALICE),
        ]

        # Config commits ([[LH-575]]): a floor raise through its door, its author recorded and announced nowhere; a floor
        # stamp set straight at the store, past every door, counted; and a disarm, the commit every door makes before its
        # own, neither.
        raised = catalog.post("/management/v1/table/lance_catalog$db$t/maintenance/floor", json={})
        assert (raised.status_code, raised.json()["version"] is not None) == (200, True), raised.text
        lance.dataset(location).update_config({FLOOR_KEY: "1"})
        lance.dataset(location).delete_config_keys(["lance.auto_cleanup.interval"])
        configs = reconcile()
        assert (configs.reannounced, configs.unauthored) == (0, 1), configs
        assert len(_commits(_follow(catalog), "lance_catalog$db$t")) == 4

        # A dataset written outside the catalog, registered, then written through the catalog by a door that stops after
        # its commit: only that last write's announcement is the catalog's, and lost.
        outside = str(tmp_path / "catalog" / "outside" / "registered")
        stock = lance.write_dataset(pa.table({"id": pa.array([0, 1], pa.int64())}), outside, data_storage_version="2.2", enable_stable_row_ids=True)
        stock = lance.write_dataset(pa.table({"id": pa.array([2], pa.int64())}), stock, mode="append", transaction_properties={"rask.author": "dex~mallory"})
        stock.create_branch("work")
        lance.dataset(outside).checkout_version(("work", None)).insert(pa.table({"id": pa.array([3], pa.int64())}))
        registered = catalog.post("/v1/table/lance_catalog$db$registered/register", json={"location": "outside/registered"})
        assert registered.status_code == 200, registered.text
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$registered/insert", content=_rows(4, 5), headers=_ARROW).status_code == 200

        after_register = reconcile()
        assert (after_register.reannounced, after_register.unauthored, after_register.unreadable) == (1, 0, 0), after_register
        assert _commits(_follow(catalog), "lance_catalog$db$registered") == [("lance_catalog$db$registered", "insert", "3", _ALICE)]

        # A write whose writer's clock runs two days behind, past the horizon, its announcement lost: a version's age
        # is the store's stamp on its manifest, never the time its writer wrote into it, so it is looked for and
        # announced rather than taken as one too old to announce, and the tick after finds it recorded.
        assert catalog.post("/v1/table/lance_catalog$db$late/create", content=_rows(0, 1), headers=_ARROW).status_code == 200
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$late/insert", content=_rows(1, 2), headers=_ARROW).status_code == 200
        _stamped_behind(catalog.post("/v1/table/lance_catalog$db$late/describe", json={"vend_credentials": False}).json()["location"], 2, timedelta(days=2))
        assert [reconcile().reannounced for _ in range(2)] == [1, 0]
        assert _commits(_follow(catalog), "lance_catalog$db$late") == [
            ("lance_catalog$db$late", "create_table", "1", _ALICE),
            ("lance_catalog$db$late", "insert", "2", _ALICE),
        ]

        # A mark above the ref's head, as a store restored alone beside this database leaves one: the tick drops it,
        # judges every version again, announces none twice, and keeps the mark its re-read confirmed.
        late_uuid = catalog.post("/v1/table/lance_catalog$db$late/describe", json={}).json()["properties"][UUID_PROPERTY]
        seeding.put_commit_mark(catalog_database.url, late_uuid, ref="", version=9)
        assert (reconcile().reannounced, seeding.commit_marks(catalog_database.url, late_uuid)) == (0, {"": 2})

        # A floor raise confirmed and its author forgotten, then its table's mark gone, as a deploy that discards every mark
        # leaves it: a raise older than the horizon is confirmed as every other version is, and counted nobody's.
        assert catalog.post("/v1/table/lance_catalog$db$floored/create", content=_rows(0, 1), headers=_ARROW).status_code == 200
        floored = catalog.post("/management/v1/table/lance_catalog$db$floored/maintenance/floor", json={})
        assert floored.status_code == 200, floored.text
        floored_uuid = catalog.post("/v1/table/lance_catalog$db$floored/describe", json={}).json()["properties"][UUID_PROPERTY]
        assert (reconcile().unauthored, seeding.commit_authors_of(catalog_database.url, floored_uuid)) == (0, [])
        floored_at = catalog.post("/v1/table/lance_catalog$db$floored/describe", json={"vend_credentials": False}).json()["location"]
        _aged(floored_at, timedelta(days=2))
        with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
            superuser.execute("DELETE FROM rask.commit_marks WHERE table_uuid = %s", (floored_uuid,))
        assert reconcile().unauthored == 0

        # A table its warehouse's delete removes while the walk reads it: the delete owes the table's deregister on its row and
        # purges its bytes after the walk listed the table's versions and before it opens one. The table has left, so its
        # read is no read the walk failed to make (measured 2026-12-20 on the dev estate: three tables of warehouses being
        # purged counted unreadable, each within a second of its bucket's purge).
        assert catalog.post("/v1/table/lance_catalog$db$gone/create", content=_rows(0, 1), headers=_ARROW).status_code == 200
        gone = catalog.post("/v1/table/lance_catalog$db$gone/describe", json={"vend_credentials": False}).json()
        gone_at = Path(str(gone["location"]).removeprefix("file://"))

        def removed_once_listed(dataset: lance.LanceDataset, version: int | str | tuple[str | None, int | None]) -> lance.LanceDataset:
            if str(dataset.uri).rstrip("/").endswith(gone_at.name):
                monkeypatch.setattr(lance.LanceDataset, "checkout_version", real_checkout)
                seeding.owe_table_step(catalog_database.url, gone["properties"][UUID_PROPERTY], step="deregister", by="a warehouse's delete")
                shutil.rmtree(gone_at)
            return real_checkout(dataset, version)

        monkeypatch.setattr(lance.LanceDataset, "checkout_version", removed_once_listed)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="catalog.api.commit_reconcile"):
            left = catalog_tick(catalog_url, commit_reconcile.walk)
        assert not gone_at.exists()
        assert (left.unreadable, [record.getMessage() for record in caplog.records if record.name == "catalog.api.commit_reconcile"]) == (0, []), left

    assert [amount for amount, _ in counted.added] == [1, 1, 1, 1, 1]
    # The create, both inserts the catalog recorded, the refused one, the registered table's insert, the late table's
    # create and insert, the floored table's create, and the removed table's create.
    assert [amount for amount, _ in unrecorded.added] == [0, 0, 1, 0, 0, 0, 0, 0, 0]
    assert [dict(attributes or {}) for _, attributes in counted.added] == [
        {"lance.catalog.operation": "create_table"},
        {"lance.catalog.operation": "insert"},
        {"lance.catalog.operation": "delete"},
        {"lance.catalog.operation": "insert"},
        {"lance.catalog.operation": "insert"},
    ]


@contextmanager
def _governed_estate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, *, reconcile_period: str = "86400"
) -> Generator[tuple[httpx.Client, str, CatalogBus]]:
    """A catalog alice is signed in to: the catalog's client, its url and its bus. The reconciler looks for a version at once (no grace)."""
    alice = {"Authorization": f"Bearer {dex_issuer.mint('alice', connector='local', audience='lance-catalog')}"}
    bus = catalog_bus(monkeypatch)
    env = _env(dex_issuer, reconcile_period=reconcile_period)
    with live_catalog(tmp_path / "catalog", monkeypatch, **env) as catalog_url, httpx.Client(base_url=catalog_url, headers=alice, timeout=60) as catalog:
        yield catalog, catalog_url, bus


def _filings(database: PostgresDatabase) -> list[tuple[str, str]]:
    """Every filing a door made of a commit it was about to make: its table's uuid and the location it names."""
    return seeding.commit_filings(database.url)


def _lapse_every_filing(database: PostgresDatabase) -> None:
    """Move every filing older than a door's lease, as the database's clock reads it once the door has stopped."""
    from catalog.services import request_lease

    with psycopg.connect(database.url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.commit_pending SET filed_at = filed_at - %s", (request_lease.LEASE + timedelta(minutes=1),))


def _filed_for(database: PostgresDatabase) -> set[str]:
    """The uuid of every table a filing names."""
    return {table for table, _location in _filings(database)}


def _uuid_of(catalog: httpx.Client, table: str) -> str:
    return catalog.post(f"/v1/table/lance_catalog$db${table}/describe", json={}).json()["properties"][UUID_PROPERTY]


@contextmanager
def _a_store_that_does_not_describe(monkeypatch: pytest.MonkeyPatch, table: str) -> Generator[None]:
    """While the block runs, the describe of ``lance_catalog$db$<table>`` fails as a store that does not answer."""
    real_describe = DirectoryNamespace.describe_table

    def describe(ns: DirectoryNamespace, request: DescribeTableRequest) -> DescribeTableResponse:
        if list(request.id or []) == ["lance_catalog", "db", table]:
            raise InternalError('IO { source: Generic { store: "S3", source: RetryError { inner: Status { status: 503 } } } }')
        return real_describe(ns, request)

    monkeypatch.setattr(DirectoryNamespace, "describe_table", describe)
    try:
        yield
    finally:
        monkeypatch.setattr(DirectoryNamespace, "describe_table", real_describe)


def test_a_table_no_door_committed_to_since_its_entries_lapsed_is_not_read_by_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        filed = _filed_for(catalog_database)
        _lapse_every_filing(catalog_database)
        read = catalog_tick(catalog_url, commit_reconcile.tick)

        idle = catalog_tick(catalog_url, commit_reconcile.tick)

        assert (_uuid_of(catalog, "t") in filed, read.tables, idle.tables, _filings(catalog_database)) == (True, len(filed), 0, [])


@contextmanager
def _a_database_that_refuses_the_recorded_commits(database: PostgresDatabase) -> Generator[None]:
    """While the block runs, the catalog's role may not read ``rask.provenance``, as an operator's revoked grant leaves it."""
    with psycopg.connect(database.url, autocommit=True) as superuser:
        superuser.execute("REVOKE SELECT ON rask.provenance FROM rask_catalog")
        try:
            yield
        finally:
            superuser.execute("GRANT SELECT ON rask.provenance TO rask_catalog")


@pytest.mark.parametrize(
    ("fault", "first", "unread", "then"),
    [
        pytest.param("store", (1, 1), {"u"}, 1, id="the-store-does-not-describe-one-table"),
        pytest.param("database", (0, 2), {"t", "u"}, 2, id="the-database-refuses-the-recorded-commits"),
    ],
)
def test_a_table_the_tick_could_not_read_keeps_its_entries_and_its_marks_and_is_announced_once_it_can_be(  # noqa: PLR0913 — the root conftest's fixtures and the case
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dex_issuer: Any,
    catalog_database: PostgresDatabase,
    fault: str,
    first: tuple[int, int],
    unread: set[str],
    then: int,
) -> None:
    """Each table's create was lost, its door stopping after its commit. A table whose name the store does not describe,
    or every table while the catalog's database refuses the read of its recorded commits, is counted unreadable and
    keeps its filed entries and its marks; the tick after, with the fault gone, announces what was lost."""
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        with _stopped_after_its_commit(monkeypatch):
            for table in ("t", "u"):
                assert catalog.post(f"/v1/table/lance_catalog$db${table}/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        uuids = {table: _uuid_of(catalog, table) for table in ("t", "u")}
        _lapse_every_filing(catalog_database)

        with _a_store_that_does_not_describe(monkeypatch, "u") if fault == "store" else _a_database_that_refuses_the_recorded_commits(catalog_database):
            ticked = catalog_tick(catalog_url, commit_reconcile.tick)
        filed = {table for table, uuid in uuids.items() if uuid in _filed_for(catalog_database)}
        marked = {table for table in unread if seeding.commit_marks(catalog_database.url, uuids[table])}
        recovered = catalog_tick(catalog_url, commit_reconcile.tick)

        assert ((ticked.reannounced, ticked.unreadable), filed, marked) == (first, unread, set())
        assert (recovered.reannounced, recovered.unreadable, _filed_for(catalog_database)) == (then, 0, set())


def test_a_version_the_tick_cannot_open_to_announce_stops_no_other_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    """Each table's create was lost, its door stopping after its commit; the store then fails to open u's version for its
    re-announcement. The tick counts that version unreadable and keeps u's entries, and still announces t."""
    from catalog.api import commit_reconcile
    from catalog.services.tables import versions

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        with _stopped_after_its_commit(monkeypatch):
            for table in ("u", "t"):
                assert catalog.post(f"/v1/table/lance_catalog$db${table}/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        unread = _uuid_of(catalog, "u")
        _lapse_every_filing(catalog_database)
        real_read = versions.read_version_and_schema

        def unopenable_for_u(location: str, so: Any, segments: list[str], **pinned: Any) -> Any:
            if segments[-1] == "u":
                raise OSError("the store did not answer")
            return real_read(location, so, segments, **pinned)

        monkeypatch.setattr(versions, "read_version_and_schema", unopenable_for_u)
        ticked = catalog_tick(catalog_url, commit_reconcile.tick)

        assert (ticked.reannounced, ticked.unreadable, _filed_for(catalog_database)) == (1, 1, {unread})


@pytest.mark.parametrize(
    ("row", "relayed"),
    [
        pytest.param("owed", 1, id="a-row-still-owed"),
        pytest.param("written-unsent", 1, id="a-row-the-tick-writes-and-the-bus-refuses"),
        pytest.param("refused", 0, id="a-row-refused"),
    ],
)
def test_a_commit_the_bus_has_not_taken_is_never_counted_or_audited_as_reannounced(  # noqa: PLR0913 — the root conftest's fixtures and the case
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    dex_issuer: Any,
    catalog_database: PostgresDatabase,
    row: str,
    relayed: int,
) -> None:
    """An insert's announcement the bus did not take. A row still owed is the relay's: the tick leaves it, and the relay
    sends it once. A row the tick writes itself (the insert's door stopped after its commit) that the bus refuses then is
    the relay's as well. A row refused is published by nobody, the refused events door's to ask for again: the catalog
    recorded the commit with it, so the tick does not announce it again. In no case does the tick count, publish or
    audit it as re-announced."""
    from catalog.api import commit_reconcile, events_relay

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        if row == "written-unsent":
            with _stopped_after_its_commit(monkeypatch):
                assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(3, 5), headers=_ARROW).status_code == 200
        else:
            bus.away = True
            assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(3, 5), headers=_ARROW).status_code == 200
        bus.away = row == "written-unsent"
        if row == "refused":
            with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
                superuser.execute(
                    "UPDATE rask.events_owed SET state = 'refused', settled_at = now(), refusal = 'oversize: staged' WHERE topic = 'lineage' AND state = 'owed'"
                )
        _lapse_every_filing(catalog_database)

        with caplog.at_level(logging.INFO, logger="lance.audit"):
            ticked = catalog_tick(catalog_url, commit_reconcile.tick)
        sent_by_the_tick = [sent for sent in bus.sent if "run" in sent.event and sent.event["run"]["facets"]["rask_lance"]["operation"] == "insert"]
        bus.away = False
        catalog_tick(catalog_url, events_relay.tick)

        inserts = [sent.message_id for sent in bus.sent if "run" in sent.event and sent.event["run"]["facets"]["rask_lance"]["operation"] == "insert"]
    audited = [record for record in caplog.records if getattr(record, "audit.action", None) == "commit_version_announced"]
    assert (ticked.reannounced, ticked.refused, sent_by_the_tick, audited, len(inserts)) == (0, 0, [], [], relayed), ticked


def test_a_table_the_walk_could_not_read_is_filed_for_the_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        for table in ("t", "u"):
            assert catalog.post(f"/v1/table/lance_catalog$db${table}/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        first, last = sorted(_uuid_of(catalog, table) for table in ("t", "u"))
        _lapse_every_filing(catalog_database)
        catalog_tick(catalog_url, commit_reconcile.tick)

        # The walk files the tables in uuid order, each in a transaction of its own: while the test holds the last one's
        # row, the first one's filing is already committed.
        with (
            _a_store_that_does_not_describe(monkeypatch, "t"),
            _a_store_that_does_not_describe(monkeypatch, "u"),
            psycopg.connect(catalog_database.url) as holder,
            ThreadPoolExecutor(max_workers=1) as walking,
        ):
            holder.execute("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %s FOR UPDATE", (last,))
            walk = walking.submit(catalog_tick, catalog_url, commit_reconcile.walk)
            until_waiting_on_a_lock(catalog_database, 1)
            filed_while_held = _filed_for(catalog_database)
            holder.commit()
            walked = walk.result(timeout=60)

        assert (walked.unreadable, filed_while_held, _filed_for(catalog_database)) == (2, {first}, {first, last})


def test_the_entries_of_a_table_no_row_holds_any_more_are_removed_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        # The table's row is gone, as it is once a dropped table is purged.
        seeding.end_trash(catalog_database.url, _uuid_of(catalog, "t"))
        _lapse_every_filing(catalog_database)

        catalog_tick(catalog_url, commit_reconcile.tick)

        assert _filings(catalog_database) == []


def test_a_version_committed_past_every_door_is_counted_by_the_walk_and_never_read_by_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        _lapse_every_filing(catalog_database)
        catalog_tick(catalog_url, commit_reconcile.tick)
        location = catalog.post("/v1/table/lance_catalog$db$t/describe", json={"vend_credentials": False}).json()["location"]
        lance.dataset(location).insert(pa.table({"id": pa.array([9], pa.int64())}))
        ticked = catalog_tick(catalog_url, commit_reconcile.tick)

        walked = catalog_tick(catalog_url, commit_reconcile.walk)

        assert (ticked.tables, ticked.unauthored, walked.unauthored) == (0, 0, 1)


@pytest.mark.parametrize(
    ("door", "request_of"),
    [
        pytest.param("insert", {"content": _rows(3, 5), "headers": _ARROW}, id="a-commit-lance-makes-in-one-call"),
        pytest.param("delete", {"json": {"predicate": "id = 0"}}, id="a-commit-the-catalog-finalizes"),
    ],
)
def test_a_doors_commit_files_its_table_for_the_next_tick(
    door: str, request_of: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        _lapse_every_filing(catalog_database)
        catalog_tick(catalog_url, commit_reconcile.tick)
        uuid_of_t = _uuid_of(catalog, "t")

        written = catalog.post(f"/v1/table/lance_catalog$db$t/{door}", **request_of)

        assert (written.status_code, _filed_for(catalog_database)) == (200, {uuid_of_t})


def _files_beside_the_index(root: Path) -> set[str]:
    """Every file under the catalog's root but the namespace index a refused create's rollback rewrites."""
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and "__manifest" not in path.parts}


def _kept_for_commits(database: PostgresDatabase) -> list[tuple[str, ...]]:
    """Every author and committed-file row the catalog's database holds, as text."""
    with psycopg.connect(database.url) as connection:
        authors = connection.execute("SELECT table_uuid::text, transaction_uuid::text, version::text FROM rask.commit_authors").fetchall()
        files = connection.execute("SELECT table_uuid::text, transaction_uuid::text, path FROM rask.committed_files").fetchall()
    return sorted([("author", *row) for row in authors] + [("file", *row) for row in files])


@contextmanager
def _a_database_that_refuses_a_filing(database: PostgresDatabase) -> Generator[None]:
    """While the block runs, the catalog's role may not file a commit, as an operator's revoked grant leaves it."""
    with psycopg.connect(database.url, autocommit=True) as superuser:
        superuser.execute("REVOKE INSERT ON rask.commit_pending FROM rask_catalog")
        try:
            yield
        finally:
            superuser.execute("GRANT INSERT ON rask.commit_pending TO rask_catalog")


@pytest.mark.parametrize(
    ("table", "door", "request_of"),
    [
        pytest.param("t", "delete", {"json": {"predicate": "id = 0"}}, id="a-commit-the-catalog-finalizes"),
        pytest.param("t", "insert", {"content": _rows(3, 5), "headers": _ARROW}, id="a-commit-lance-makes-in-one-call"),
        pytest.param("new", "create", {"content": _rows(0, 3), "headers": _ARROW}, id="a-create"),
    ],
)
def test_a_door_that_cannot_file_its_commit_makes_none_and_leaves_nothing(
    table: str, door: str, request_of: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    from catalog.api import commit_reconcile
    from catalog.core.config import get_settings

    with _governed_estate(tmp_path, monkeypatch, dex_issuer) as (catalog, catalog_url, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        _lapse_every_filing(catalog_database)
        catalog_tick(catalog_url, commit_reconcile.tick)
        root = Path(get_settings().registry_root.removeprefix("file://"))
        before = (_files_beside_the_index(root), _kept_for_commits(catalog_database))

        with _a_database_that_refuses_a_filing(catalog_database):
            answered = catalog.post(f"/v1/table/lance_catalog$db${table}/{door}", **request_of)

        assert (answered.status_code, _files_beside_the_index(root), _kept_for_commits(catalog_database)) == (500, *before), answered.text


def test_a_catalog_that_runs_no_reconciler_files_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, catalog_database: PostgresDatabase
) -> None:
    with _governed_estate(tmp_path, monkeypatch, dex_issuer, reconcile_period="0") as (catalog, _, _bus):
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW).status_code == 200

        deleted = catalog.post("/v1/table/lance_catalog$db$t/delete", json={"predicate": "id = 0"})

        assert (deleted.status_code, _filings(catalog_database)) == (200, [])
