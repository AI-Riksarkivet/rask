"""A catalog that stops between a commit and its announcement announces the commit later, once, for its author.

Each door files its table before it commits. The tick reads the tables that were filed, and the slower walk reads every
table, so only the walk finds a version that was committed straight to the store.
"""

import json
import logging
import shutil
import struct
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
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
from lakehouse.lancekit.manifest_names import committed_version
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.integration.live_catalog import CatalogBus, catalog_bus, catalog_tick, live_catalog
from tests.postgres_server import PostgresDatabase
from tests.traces import trace_id_of


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_TOPIC: Final = "lineage.events.v1"
_ALICE: Final = "dex~alice"
_TRACE: Final = "4bf92f3577b34da6a3ce929d0e0e4736"
_TRACED: Final = {"traceparent": f"00-{_TRACE}-00f067aa0ba902b7-01"}


@contextmanager
def _stopped_after_its_commit(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """While the block runs, a door writes neither the event nor the provenance of its commit, as if its process had died."""

    async def stopped(self: OwedPublisher, *args: object) -> Delivery:
        return Delivery(owing=False)

    with monkeypatch.context() as stopping:
        stopping.setattr(OwedPublisher, "owe", stopped)
        yield


def _env(dex_issuer: Any, *, reconcile_period: str = "86400") -> dict[str, str]:  # noqa: ANN401 — the root conftest's DexIssuer
    """The environment of a catalog that signs alice in, and whose tick looks for a version as soon as it is committed."""
    return {
        "LANCE_COMMIT_RECONCILE_GRACE_SECONDS": "0",
        # Doors file their commits only when this is set. A day keeps the timer itself from ticking during the test, except
        # once at the start.
        "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": reconcile_period,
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
    """Reads the commit feed as a pipeline does, from the last cursor until a page brings nothing new."""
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
    """Returns `(table, operation, version, author)` of each served event that announces a write of `table`."""
    found = []
    for entry in served:
        event: Mapping[str, Any] = entry["event"]["data"]
        for output in event.get("outputs") or []:
            if output["name"] == table:
                facets = event["run"]["facets"]
                author = (facets.get("rask_author") or {}).get("sub")
                found.append((output["name"], facets["rask_lance"]["operation"], output["facets"]["version"]["datasetVersion"], author))
    return found


def _stamped_behind(location: str, version: int, behind: timedelta) -> None:
    """Rewrites the manifest of `version` as a writer whose clock runs `behind` would have written it.

    The time is field 7 of the manifest. Its seconds must keep their encoded length, or the file's offsets would be wrong.
    """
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
    """A metrics counter that records what it is given."""

    def __init__(self) -> None:
        self.added: list[tuple[int, Mapping[str, str] | None]] = []

    def add(self, amount: int, attributes: Mapping[str, str] | None = None) -> None:
        self.added.append((amount, attributes))


def _failing(described: list[str], error: Exception) -> Callable[[DirectoryNamespace, DescribeTableRequest], DescribeTableResponse]:
    """Returns a describe that raises `error` for the name `described` and works for every other."""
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
        # The commit itself records the caller's trace and the person it was made for, so a late announcement can name both.
        for_carol = _TRACED | {"x-lance-originator": "dex~carol"}
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$t/create", content=_rows(0, 3), headers=_ARROW | for_carol).status_code == 200
            assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(3, 5), headers=_ARROW | for_carol).status_code == 200
            # The catalog finalizes a delete's commit itself. Lance commits the create and the insert.
            assert catalog.post("/v1/table/lance_catalog$db$t/delete", json={"predicate": "id = 0"}, headers=for_carol).status_code == 200
        # A declared table has no version yet, which must not count as one the tick could not read.
        assert catalog.post("/v1/table/lance_catalog$db$declared/declare", json={}).status_code == 200
        assert (on_t(), _commits(_follow(catalog), "lance_catalog$db$t")) == ([], [])

        # A store that does not answer must not look like a table that is gone, so the failure is counted and logged. A
        # table of a deactivated warehouse is refused as well, which is no failure.
        real_describe = DirectoryNamespace.describe_table
        outage = InternalError('IO { source: Generic { store: "S3", source: RetryError { inner: Status { status: 503 } } } }')
        unannounced: list[commit_reconcile.CommitReconcileTick] = []
        # The timer ticked once when the catalog started, and may have logged.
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

        # The store fails to open one version, once. The tick after must still find it, and every version behind it.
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
        # The relay sends the events that are still owed. The tick sent these itself, so each must be on the bus once.
        catalog_tick(catalog_url, events_relay.tick)
        assert (sorted(Counter(sent.message_id for sent in on_t()).values()), sorted(audited)) == ([1, 1, 1], [1, 2, 3])
        assert [trace_id_of(sent.envelope.get("traceparent") or "") for sent in on_t()] == [_TRACE] * 3
        assert [sent.event["run"]["facets"]["rask_lance"].get("originator") for sent in on_t()] == ["dex~carol"] * 3
        assert _commits(_follow(catalog), "lance_catalog$db$t") == [
            ("lance_catalog$db$t", "create_table", "1", _ALICE),
            ("lance_catalog$db$t", "insert", "2", _ALICE),
            ("lance_catalog$db$t", "delete", "3", _ALICE),
        ]

        # The tick forgets the authors of the commits it has judged and moves the table's mark, in one transaction. When the
        # database refuses the delete, the mark must not move either, so that the next tick reads those versions again.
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

        # The database refuses the author of an insert whose announcement is lost as well. The rows are committed all the
        # same, but nobody can be named for them.
        real_record = commit_rows.record_author

        async def unrecorded_author(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — the record's own arguments
            raise InternalError("the catalog's database refused the write")

        monkeypatch.setattr(commit_rows, "record_author", unrecorded_author)
        with caplog.at_level(logging.ERROR, logger="catalog.services.commit_authors"), _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$t/insert", content=_rows(5, 6), headers=_ARROW).status_code == 200
        monkeypatch.setattr(commit_rows, "record_author", real_record)
        missed = [(record.levelno, record.getMessage()) for record in caplog.records if record.name == "catalog.services.commit_authors"]
        assert missed == [(logging.ERROR, "commit_author_unrecorded")]

        # Two versions are committed straight to the store. The first reuses the transaction uuid of an insert alice made and
        # names mallory as its author, and must be announced for neither. The transaction of the second cannot be read.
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

        # A door commits the removal of a table's auto-cleanup keys before its own write, so such a commit is not counted.
        # Any other change of the config that no door made is.
        lance.dataset(location).update_config({"past.every.door": "1"})
        lance.dataset(location).delete_config_keys(["lance.auto_cleanup.interval"])
        configs = reconcile()
        assert (configs.reannounced, configs.unauthored) == (0, 1), configs
        assert len(_commits(_follow(catalog), "lance_catalog$db$t")) == 4

        # A dataset with a history of its own is registered. What was committed before that is not the catalog's to announce
        # or to count, on main or on the branch.
        outside = str(tmp_path / "catalog" / "outside" / "registered")
        stock = lance.write_dataset(pa.table({"id": pa.array([0, 1], pa.int64())}), outside, data_storage_version="2.2", enable_stable_row_ids=True)
        stock = lance.write_dataset(pa.table({"id": pa.array([2], pa.int64())}), stock, mode="append", transaction_properties={"rask.author": "dex~mallory"})
        stock.create_branch("work")
        lance.dataset(outside).checkout_version(("work", None)).insert(pa.table({"id": pa.array([3], pa.int64())}))
        registered = catalog.post("/v1/table/lance_catalog$db$registered/register", json={"location": "outside/registered"})
        assert registered.status_code == 200, registered.text
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$registered/insert", content=_rows(4, 5), headers=_ARROW).status_code == 200
            overwritten = catalog.post(
                "/v1/table/lance_catalog$db$registered/create", params={"mode": "Overwrite"}, content=_rows(5, 6), headers=_ARROW | for_carol
            )
            assert overwritten.status_code == 200, overwritten.text

        after_register = reconcile()
        assert (after_register.reannounced, after_register.unauthored, after_register.unreadable) == (2, 0, 0), after_register
        assert _commits(_follow(catalog), "lance_catalog$db$registered") == [
            ("lance_catalog$db$registered", "insert", "3", _ALICE),
            ("lance_catalog$db$registered", "overwrite_table", "4", _ALICE),
        ]
        facets = [sent.event["run"]["facets"]["rask_lance"] for sent in bus.sent if sent.topic == _TOPIC and "run" in sent.event]
        assert {facet["operation"]: facet.get("originator") for facet in facets[-2:]} == {"insert": None, "overwrite_table": "dex~carol"}

        # The tick leaves versions that are too old. It must go by the store's time, or this insert, made by a writer whose
        # clock is two days behind, would never be announced.
        assert catalog.post("/v1/table/lance_catalog$db$late/create", content=_rows(0, 1), headers=_ARROW).status_code == 200
        with _stopped_after_its_commit(monkeypatch):
            assert catalog.post("/v1/table/lance_catalog$db$late/insert", content=_rows(1, 2), headers=_ARROW).status_code == 200
        _stamped_behind(catalog.post("/v1/table/lance_catalog$db$late/describe", json={"vend_credentials": False}).json()["location"], 2, timedelta(days=2))
        assert [reconcile().reannounced for _ in range(2)] == [1, 0]
        assert _commits(_follow(catalog), "lance_catalog$db$late") == [
            ("lance_catalog$db$late", "create_table", "1", _ALICE),
            ("lance_catalog$db$late", "insert", "2", _ALICE),
        ]

        # The mark says up to which version the tick has read. After a restore of the store alone it can lie above the
        # table's latest version, and would then hide the commits to come.
        late_uuid = catalog.post("/v1/table/lance_catalog$db$late/describe", json={}).json()["properties"][UUID_PROPERTY]
        seeding.put_commit_mark(catalog_database.url, late_uuid, ref="", version=9)
        assert (reconcile().reannounced, seeding.commit_marks(catalog_database.url, late_uuid)) == (0, {"": 2})

        # The delete of a warehouse removes a table after the walk has listed its versions and before it opens one. The table
        # is gone, which is no failure to read it.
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

    assert [amount for amount, _ in counted.added] == [1, 1, 1, 1, 1, 1]
    # One entry for each insert without a key, in order. The second is the one whose author the database refused.
    assert [amount for amount, _ in unrecorded.added] == [0, 1, 0, 0, 0]
    assert [dict(attributes or {}) for _, attributes in counted.added] == [
        {"lance.catalog.operation": "create_table"},
        {"lance.catalog.operation": "insert"},
        {"lance.catalog.operation": "delete"},
        {"lance.catalog.operation": "insert"},
        {"lance.catalog.operation": "overwrite_table"},
        {"lance.catalog.operation": "insert"},
    ]


@contextmanager
def _governed_estate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dex_issuer: Any, *, reconcile_period: str = "86400"
) -> Generator[tuple[httpx.Client, str, CatalogBus]]:
    """Yields a client signed in as alice, the catalog's url and its bus."""
    alice = {"Authorization": f"Bearer {dex_issuer.mint('alice', connector='local', audience='lance-catalog')}"}
    bus = catalog_bus(monkeypatch)
    env = _env(dex_issuer, reconcile_period=reconcile_period)
    with live_catalog(tmp_path / "catalog", monkeypatch, **env) as catalog_url, httpx.Client(base_url=catalog_url, headers=alice, timeout=60) as catalog:
        yield catalog, catalog_url, bus


def _filings(database: PostgresDatabase) -> list[tuple[str, str]]:
    """Returns the table uuid and the location of each filing."""
    return seeding.commit_filings(database.url)


def _lapse_every_filing(database: PostgresDatabase) -> None:
    """Ages every filing past a door's lease. Only then may the tick remove it."""
    from catalog.services import request_lease

    with psycopg.connect(database.url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.commit_pending SET filed_at = filed_at - %s", (request_lease.LEASE + timedelta(minutes=1),))


def _filed_for(database: PostgresDatabase) -> set[str]:
    return {table for table, _location in _filings(database)}


def _uuid_of(catalog: httpx.Client, table: str) -> str:
    return catalog.post(f"/v1/table/lance_catalog$db${table}/describe", json={}).json()["properties"][UUID_PROPERTY]


@contextmanager
def _a_store_that_does_not_describe(monkeypatch: pytest.MonkeyPatch, table: str) -> Generator[None]:
    """While the block runs, a describe of `table` fails as when the store does not answer."""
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
    """While the block runs, the catalog may not read `rask.provenance`, which says what has been announced."""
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
    """Two tables are created and neither create is announced. The filings are what sends the next tick back to a table, so
    one that could not be read must keep them."""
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
    """Two tables are created and neither create is announced. The store then fails to open the version of `u`."""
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
    """The bus did not take the event of an insert. An event still owed is sent later by the relay, once. One that was
    refused for good is sent again only when an operator asks for it."""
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

        # The walk must file each table in a transaction of its own, or it would hold several rows at once and could
        # deadlock with a delete. It goes in uuid order, so while the test holds the last row the first filing is committed.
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
        # Purging a dropped table deletes its row.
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
    """Returns every file under `root` except the namespace index, which even a refused create rewrites."""
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and "__manifest" not in path.parts}


def _kept_for_commits(database: PostgresDatabase) -> list[tuple[str, ...]]:
    """Returns the rows of recorded authors and committed files, as text."""
    with psycopg.connect(database.url) as connection:
        authors = connection.execute("SELECT table_uuid::text, transaction_uuid::text, version::text FROM rask.commit_authors").fetchall()
        files = connection.execute("SELECT table_uuid::text, transaction_uuid::text, path FROM rask.committed_files").fetchall()
    return sorted([("author", *row) for row in authors] + [("file", *row) for row in files])


@contextmanager
def _a_database_that_refuses_a_filing(database: PostgresDatabase) -> Generator[None]:
    """While the block runs, the catalog may not file a commit."""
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
