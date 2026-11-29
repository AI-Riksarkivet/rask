"""Deletion protection on the TABLE and NAMESPACE rungs.

The warehouse door's Decision-5 contract extended to where the gap was sharpest: a table drop
deletes BYTES, and until the trash-namespace undrop lands nothing stands behind it. The invariants
under test are the contract's whole content:

- a protected object REFUSES its destructive doors 409 (drop, deregister, rename — rename deletes
  the source's bytes);
- ``force=true`` turns the protection lock and NOTHING else;
- the guard runs BEFORE the native call, so a refused drop leaves the object untouched;
- the record dies with the object — a reused id must not inherit protection nobody set on it;
- an unprotected object's doors behave exactly as before (the flag is opt-in).

Registry round-trips against a LOCAL filesystem control root (the real store primitive, no mocks);
the native namespace is a recording stand-in so a refusal can assert the native call NEVER ran.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from lance_namespace import (
    CreateNamespaceResponse,
    DeregisterTableResponse,
    DescribeNamespaceResponse,
    DescribeTableResponse,
    DropNamespaceResponse,
    InternalError,
    InvalidTableStateError,
    ListNamespacesResponse,
    ListTablesResponse,
    NamespaceNotEmptyError,
    RegisterTableResponse,
    TableNotFoundError,
)
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.dependencies import Resolver
from catalog.api.idempotency import KeyedDoor
from catalog.core.config import Settings
from catalog.services import table_claims
from catalog.services.table_claims import ResolvedTable
from lakehouse.database import Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import location_claims, protection
from lakehouse.storage.options import StorageOptions
from tests.app_state import app_holding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.unit.named_resolver import door_resolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


#: The root the stand-in backend lays its tables out under (:func:`_location`).
#: A local root nothing is stored at: a destroy finds no byte to delete, and no store is reached.
_ROOT = "/nonexistent/bkt"


def _resolver(settings: Settings, ns: Any, monkeypatch: pytest.MonkeyPatch, *, database: Database | None = None) -> Resolver:
    """The catalog's own request resolver, routing every name to the stand-in backend ``ns``, as the lifespan's estate
    connection would; a request routed by a warehouse's row reads it from ``database``."""
    from starlette.requests import Request

    from catalog.api import dependencies

    async def _estate(*_a: Any, **_k: Any) -> Any:
        return ns

    monkeypatch.setattr(dependencies, "estate_namespace", _estate)
    scope: dict[str, Any] = {"type": "http", "query_string": b"", "headers": []}
    return Resolver(Request(scope if database is None else {**scope, "app": app_holding(database=database)}), settings)


def _settings(tmp_path: Any, *, grace_days: int = 0) -> Settings:
    """``grace_days=0`` is also the SHIPPED default (#75): recoverable drops are opt-in, because a
    grace period changes what `drop_table` means for every existing caller. The trash tests below
    pass it explicitly, which is exactly how a deployment turns the feature on."""
    return catalog_settings(trash_grace_days=grace_days, control_root=f"file://{tmp_path}", s3_endpoint_url="http://localhost:9")


def _uuid(canonical: str) -> str:
    """The uuid the catalog minted for the object named ``canonical`` (ADR 0173 §2).

    Derived from the name only so a stand-in backend can answer it without a store; every record is keyed by it, never
    by the name.
    """
    return str(uuid5(NAMESPACE_URL, canonical))


def _location(segments: list[str]) -> str:
    return f"{_ROOT}/{'_'.join(segments)}.lance"


def _stand(settings: Settings, *tables: str) -> None:
    """Each table's location claim, recording its uuid, as the door that made the table took it."""
    store = table_claims.claim_store(settings)
    for canonical in tables:
        segments = canonical.split("$")
        location_claims.take(store, _location(segments), canonical, segments=segments, is_gone=lambda _claim: False, uuid=_uuid(canonical))


class _RecordingNamespace:
    """Counts native calls — a refused door must never reach the backend.

    It describes a namespace with the ``rask.uuid`` property and a table at its location, as the real backend answers
    for objects the catalog's doors made.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def describe_table(self, request: Any) -> Any:
        return DescribeTableResponse(location=_location(request.id), is_only_declared=False)

    def describe_namespace(self, request: Any) -> Any:
        return DescribeNamespaceResponse(properties={UUID_PROPERTY: _uuid("$".join(request.id))})

    def deregister_table(self, request: Any) -> Any:
        self.calls.append("deregister_table")
        return DeregisterTableResponse(id=request.id, location=_location(request.id))

    def drop_namespace(self, request: Any) -> Any:
        self.calls.append("drop_namespace")
        return DropNamespaceResponse()

    def list_namespaces(self, request: Any) -> Any:
        return ListNamespacesResponse(namespaces=[])

    def list_tables(self, request: Any) -> Any:
        tables = ["pages"] if request.id == ["bronze"] else []
        return ListTablesResponse(tables=tables)


def _protect(settings: Settings, kind: str, canonical: str) -> None:
    protection.set_protection(
        settings.registry_root,
        settings.storage_options(),
        protection.ProtectionRecord.model_validate({"kind": kind, "id": canonical, "uuid": _uuid(canonical), "protected": "true", "set_by": "test"}),
    )


# ---------------------------------------------------------------- the store


def test_protection_roundtrip_and_absence_means_unprotected(tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    so = settings.storage_options()
    pages = _uuid("bronze$pages")
    assert protection.get_protection(settings.registry_root, so, "table", uuid=pages) is None
    _protect(settings, "table", "bronze$pages")
    record = protection.get_protection(settings.registry_root, so, "table", uuid=pages)
    assert record is not None and (record.protected, record.stored()["protected"]) == (True, "true")
    assert protection.get_protection(settings.registry_root, so, "table", uuid="bronze$pages") is None, "a record is keyed by the uuid, never the name"
    assert protection.clear_protection(settings.registry_root, so, "table", uuid=pages) is True
    assert protection.get_protection(settings.registry_root, so, "table", uuid=pages) is None
    assert protection.clear_protection(settings.registry_root, so, "table", uuid=pages) is False


@pytest.mark.parametrize(("flag", "armed"), [("TRUE", True), (True, True), ("False", False)], ids=["text-in-capitals", "a-json-true", "false"])
def test_the_flag_reads_one_way_for_the_guard_and_for_the_door_that_answers_it(tmp_path: Any, flag: object, armed: bool) -> None:
    """One reading of a stored flag, which the protection door answers and the drop's guard acts on."""
    from pathlib import Path

    from catalog.api.v1.endpoints import tables as t_ep
    from lakehouse.records.record_store import record_key

    settings = _settings(tmp_path)
    filed = Path(settings.registry_root.removeprefix("file://")) / record_key(protection.PREFIX, "table", _uuid("bronze$pages"))
    filed.parent.mkdir(parents=True, exist_ok=True)
    filed.write_text(json.dumps({"kind": "table", "id": "bronze$pages", "uuid": _uuid("bronze$pages"), "protected": flag, "set_by": 7}))

    answered = asyncio.run(t_ep.get_table_protection(id="bronze$pages", table=_resolved(settings), settings=settings))
    ns: Any = _RecordingNamespace()
    try:
        _drop_table(settings, ns)
        refused = False
    except InvalidTableStateError:
        refused = True

    assert (answered.protected, answered.set_by, refused, bool(ns.calls)) == (armed, None, armed, not armed)


def test_kinds_do_not_collide(tmp_path: Any) -> None:
    """A namespace and a table sharing a key are separate records."""
    settings = _settings(tmp_path)
    so = settings.storage_options()
    _protect(settings, "table", "bronze")
    assert protection.get_protection(settings.registry_root, so, "namespace", uuid=_uuid("bronze")) is None


# ---------------------------------------------------------------- the guard contract


# ---------------------------------------------------------------- the doors (shipped handlers)


def _resolved(settings: Settings) -> ResolvedTable:
    """The table the door's name resolved to, as the router's resolution hands it to the handler."""
    _stand(settings, "bronze$pages")
    location = _location(["bronze", "pages"])
    return ResolvedTable(segments=["bronze", "pages"], location=location, claim=location_claims.read(table_claims.claim_store(settings), location))


def _with_database[T](door: Callable[[Database], Awaitable[T]]) -> T:
    """Run ``door`` as its route runs it: on an event loop of its own, the catalog's database open around it."""

    async def _ran() -> T:
        async with opened_catalog_database() as database:
            return await door(database)

    return asyncio.run(_ran())


def _drop_table(settings: Settings, ns: Any, *, force: bool = False) -> Any:
    from catalog.api.v1.endpoints import tables as t_ep

    async def _dropped() -> Any:  # noqa: ANN401 — the door's own answer
        async with opened_catalog_database() as database:
            return await t_ep.drop_table(
                context=AuthzContext(client=None, settings=settings, token=None),
                database=database,
                id="bronze$pages",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,  # structural stand-in, recorded not mocked
                table=_resolved(settings),
                announcer=unfiled(NoopControlEmitter()),
                so=StorageOptions(),
                force=force,
                uuids=NO_OBJECT_UUIDS,
            )

    return asyncio.run(_dropped())


def test_a_protected_table_refuses_drop_and_the_native_call_never_ran(tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    _protect(settings, "table", "bronze$pages")
    ns: Any = _RecordingNamespace()
    with pytest.raises(InvalidTableStateError, match="protected against deletion"):
        _drop_table(settings, ns)
    assert ns.calls == [], "the guard must run BEFORE the native call — bytes were touched"


@pytest.mark.parametrize(
    "body",
    [
        '["protected"]',
        "null",
        '{"protected": "tr',
        '{"kind": "table", "uuid": "UUID", "protected": "maybe"}',
        # A word a lax boolean parse would read as false, and so as unprotected.
        '{"kind": "table", "uuid": "UUID", "protected": "no"}',
        '{"kind": "table", "uuid": "UUID"}',
    ],
    ids=["a-list", "null", "cut-short", "a-flag-neither-true-nor-false", "a-word-for-false", "no-flag"],
)
def test_a_protection_record_that_cannot_be_read_refuses_the_drop_and_is_never_read_as_unprotected(tmp_path: Any, body: str) -> None:
    """A record is filed for the table and is no protection record. Whether its owner armed it is unknown, so the drop
    is refused before the native call, by the key the record is filed under."""
    from pathlib import Path

    from lakehouse.records.record_store import record_key

    settings = _settings(tmp_path)
    key = record_key(protection.PREFIX, "table", _uuid("bronze$pages"))
    filed = Path(settings.registry_root.removeprefix("file://")) / key
    filed.parent.mkdir(parents=True, exist_ok=True)
    filed.write_text(body.replace("UUID", _uuid("bronze$pages")))
    ns: Any = _RecordingNamespace()

    with pytest.raises(InternalError, match=key):
        _drop_table(settings, ns)

    assert ns.calls == []


def test_force_drops_a_protected_table_and_the_record_dies_with_it(tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    so = settings.storage_options()
    _protect(settings, "table", "bronze$pages")
    ns: Any = _RecordingNamespace()
    _drop_table(settings, ns, force=True)
    assert ns.calls == ["deregister_table"]
    assert protection.get_protection(settings.registry_root, so, "table", uuid=_uuid("bronze$pages")) is None, "the record must die with its table"


def test_a_protected_table_refuses_deregister_too(tmp_path: Any) -> None:
    """Deregister keeps bytes but removes the object from GOVERNANCE — leaving it ungated would make
    'deregister, then delete the files by hand' the unprotected path around the protected drop."""
    from catalog.api.v1.endpoints import tables as t_ep

    settings = _settings(tmp_path)
    _protect(settings, "table", "bronze$pages")
    ns: Any = _RecordingNamespace()
    with pytest.raises(InvalidTableStateError, match="protected against deletion"):
        _with_database(
            lambda database: t_ep.deregister_table(
                database=database,
                context=AuthzContext(client=None, settings=settings, token=None),
                id="bronze$pages",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                table=_resolved(settings),
                control=NoopControlEmitter(),
                announcer=unfiled(NoopControlEmitter()),
                uuids=NO_OBJECT_UUIDS,
            )
        )
    assert ns.calls == []


def test_a_protected_namespace_refuses_drop(tmp_path: Any) -> None:
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path)
    _protect(settings, "namespace", "bronze")
    ns: Any = _RecordingNamespace()
    with pytest.raises(NamespaceNotEmptyError, match="protected against deletion"):
        _with_database(
            lambda database: n_ep.drop_namespace(
                database=database,
                context=AuthzContext(client=None, settings=settings, token=None),
                id="bronze",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                resolver=door_resolver(settings),
                announcer=unfiled(NoopControlEmitter()),
                body=None,
                uuids=NO_OBJECT_UUIDS,
            )
        )
    assert ns.calls == []


# ---------------------------------------------------------------- the protection doors themselves


def test_the_protection_door_sets_and_clears_the_record(tmp_path: Any) -> None:
    from catalog.api.v1.endpoints import tables as t_ep

    settings = _settings(tmp_path)
    so = settings.storage_options()
    result = asyncio.run(
        t_ep.set_table_protection(
            id="bronze$pages",
            body=t_ep.SetProtectionRequest(protected=True),
            table=_resolved(settings),
            settings=settings,
            token=None,
            control=NoopControlEmitter(),
        )
    )
    assert result.protected is True
    armed = protection.get_protection(settings.registry_root, so, "table", uuid=_uuid("bronze$pages"))
    assert armed is not None and armed.set_by == "anonymous"
    result = asyncio.run(
        t_ep.set_table_protection(
            id="bronze$pages",
            body=t_ep.SetProtectionRequest(protected=False),
            table=_resolved(settings),
            settings=settings,
            token=None,
            control=NoopControlEmitter(),
        )
    )
    assert result.protected is False
    assert protection.get_protection(settings.registry_root, so, "table", uuid=_uuid("bronze$pages")) is None


# ---------------------------------------------------------------- #75 trash / undrop


def test_expired_selects_only_past_deadlines_and_never_deletes(tmp_path: Any) -> None:
    """``expired`` is a SELECTION. It is the report half of a reclaimer whose false positive costs a
    table someone was still inside their window to recover."""
    from datetime import UTC, datetime, timedelta

    from lakehouse.records import trash

    now = datetime(2026, 8, 4, 12, 0, tzinfo=UTC)
    fresh = trash.make_record("ns$fresh", uuid=_uuid("ns$fresh"), location="s3://b/fresh", dropped_by="u", grace_days=7, now=now)
    old = trash.make_record("ns$old", uuid=_uuid("ns$old"), location="s3://b/old", dropped_by="u", grace_days=7, now=now - timedelta(days=30))
    due = trash.expired([fresh, old], now=now)
    assert [r.id for r in due] == ["ns$old"]
    assert trash.read({"expires_at": "2000-01-01T00:00:00"}, at="a record of this test's").past_deadline(), "a stamp written without an offset is read as UTC"


def test_a_record_that_is_no_trash_record_is_refused_by_its_key_and_never_read_as_absent(tmp_path: Any) -> None:
    """A record whose name is not text cannot be acted on. Every read a caller decides from refuses it by the key it is
    filed under, so its object is never taken for gone (a location's claim is handed on only when no record keeps it);
    the listing that feeds a report leaves it out and says so."""
    from lakehouse.records import trash
    from tests import seeding

    root, options, uuid = str(tmp_path), StorageOptions(), "5d0a6c0e-7c1b-4e0a-9f4e-3b1f6f0c2a55"
    seeding.put_trash(root, options, {"id": ["not", "text"], "uuid": uuid, "location": "s3://bucket/t"})
    refused: list[str] = []

    for read in (lambda: trash.get(root, options, uuid), lambda: trash.every_record(root, options), lambda: trash.named(root, options, "w$t")):
        with pytest.raises(trash.UnreadableTrashRecordError) as raised:
            read()
        refused.append(str(raised.value))

    assert all(trash.key(uuid) in message for message in refused), refused
    assert (trash.keeps(root, options, uuid), trash.list_all(root, options)) == (True, [])


def test_a_record_whose_body_is_json_null_is_refused_and_never_read_as_absent(tmp_path: Any) -> None:
    """A body of ``null`` is a record that is filed and holds nothing, not a key nothing is filed under: the read a caller
    decides from refuses it, as it does any body that is no object, and agrees with the presence check."""
    from pathlib import Path

    from lakehouse.records import trash

    root, options, uuid = str(tmp_path), StorageOptions(), "5d0a6c0e-7c1b-4e0a-9f4e-3b1f6f0c2a57"
    filed = Path(root) / trash.key(uuid)
    filed.parent.mkdir(parents=True)
    filed.write_text("null")

    with pytest.raises(trash.UnreadableTrashRecordError, match="not a JSON object"):
        trash.get(root, options, uuid)
    assert trash.keeps(root, options, uuid)


def test_a_record_is_read_whatever_its_bookkeeping_holds(tmp_path: Any) -> None:
    """Who dropped it and why the purge last declined it decide nothing, so a record that holds neither as written is
    still the record of its object: read as dropped by nobody known and never refused."""
    from lakehouse.records import trash
    from tests import seeding

    root, options, uuid = str(tmp_path), StorageOptions(), "5d0a6c0e-7c1b-4e0a-9f4e-3b1f6f0c2a56"
    seeding.put_trash(root, options, {"id": "w$t", "uuid": uuid, "location": "s3://bucket/t/", "dropped_by": None, "last_refusal": "once", "attempts": True})

    record = trash.get(root, options, uuid)

    assert record is not None
    assert (record.id, record.location, record.dropped_by, record.last_refusal, record.attempts) == ("w$t", "s3://bucket/t", "anonymous", None, None)
    # Whatever a drop files reads back as itself, so a judge comparing what is stored with what was filed finds it.
    kinds: list[tuple[trash.TrashKind, dict[str, str] | None]] = [("table", None), ("namespace", {"rask.requires_run": "true"})]
    filed = [
        trash.make_record(
            "w$t",
            uuid=uuid,
            location=location,
            dropped_by=by,
            grace_days=1.5,
            kind=kind,
            properties=props,
            namespace_uuid=parent,
            cascade=parent,
            residue=residue,
            drop=drop,
        )
        for location in ("", "s3://bucket/t/")
        for by in (None, "user:alice")
        for kind, props in kinds
        for parent in (None, uuid)
        for residue in (False, True)
        for drop in (None, "0" * 32)
    ]
    assert [trash.read(made.stored(), at="a record of this test's") for made in filed] == filed
    assert all(trash.read(made.model_copy(update={"detached": True}).stored(), at="a record of this test's").detached for made in filed)


def test_an_undated_or_unparseable_record_is_not_expired(tmp_path: Any) -> None:
    """ "We do not know when this expires" must read as "not yet" — the same fail-toward-not-deleting
    stance the sweep takes when the policy registry is unreadable."""
    from lakehouse.records import trash

    assert trash.expired([trash.read(held, at="a record of this test's") for held in ({"id": "a"}, {"id": "b", "expires_at": "not-a-date"})]) == []


class _TrashableNamespace(_RecordingNamespace):
    """Adds the describe/deregister/register trio the #75 drop→undrop path drives."""

    def describe_table(self, request: Any) -> Any:
        self.calls.append("describe_table")
        return super().describe_table(request)

    def register_table(self, request: Any) -> Any:
        self.calls.append(f"register_table:{request.location}")
        return RegisterTableResponse(location=request.location)


def test_purge_true_still_destroys_immediately(tmp_path: Any) -> None:
    """The explicit opt-out: a caller who means 'destroy the bytes now' says so, and no trash is filed."""
    from lakehouse.records import trash

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _TrashableNamespace()
    from catalog.api.v1.endpoints import tables as t_ep

    _with_database(
        lambda database: t_ep.drop_table(
            database=database,
            id="bronze$pages",
            keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
            ns=ns,
            table=_resolved(settings),
            context=AuthzContext(client=None, settings=settings, token=None),
            announcer=unfiled(NoopControlEmitter()),
            so=StorageOptions(),
            force=False,
            purge=True,
            uuids=NO_OBJECT_UUIDS,
        )
    )
    assert "deregister_table" in ns.calls
    assert trash.list_all(settings.registry_root, settings.storage_options()) == []


def test_undrop_without_a_record_is_an_honest_404(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired or never-trashed drop is genuinely unrecoverable — say so, rather than a 200 that
    recovers nothing."""
    from catalog.api.v1.endpoints import tables as t_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _TrashableNamespace()
    with pytest.raises(TableNotFoundError, match="no recoverable drop"):
        asyncio.run(
            t_ep.undrop_table(
                id="bronze$gone",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoopControlEmitter()),
                uuids=NO_OBJECT_UUIDS,
                resolver=_resolver(settings, ns, monkeypatch),
            )
        )


def test_a_recoverable_drop_keeps_the_owner_grants(tmp_path: Any) -> None:
    """Found by driving the DEPLOYED catalog, not by a unit test (these run FGA off): the drop revoked
    the table's tuples unconditionally, so after a recoverable drop the one person who needed to undrop
    it — its owner — was denied. A recoverable drop leaves an object that still exists; its grants die
    with the BYTES (at purge, or when expiry reclaims it), not with the pointer."""
    from unittest.mock import AsyncMock

    from catalog.api.authz import object_grants

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _TrashableNamespace()
    revoked = AsyncMock()
    original = object_grants.revoke_ownership
    object_grants.revoke_ownership = revoked
    try:
        _drop_table(settings, ns)
    finally:
        object_grants.revoke_ownership = original
    revoked.assert_not_awaited()


def test_a_cascade_refuses_when_a_descendant_is_protected(tmp_path: Any) -> None:
    """A cascade destroys children inside one native call, where they never reach a door, so without this guard a
    protected table under a cascade-dropped namespace dies silently. The refusal names the protected descendant:
    "something in here is protected" is not an answer anyone can act on.

    It refuses as a table (code 19) though the door is a namespace's. The namespace here is non-empty, so
    `NamespaceNotEmpty` would read as an instruction: a generated client would empty the container and retry, dropping
    every unprotected sibling on the way, and still never pass the one protected table. The code names the obstruction,
    not the door."""
    from lance_namespace import DropNamespaceRequest

    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path)
    _stand(settings, "bronze$pages")
    _protect(settings, "table", "bronze$pages")
    ns: Any = _RecordingNamespace()
    with pytest.raises(InvalidTableStateError, match="bronze\\$pages"):
        _with_database(
            lambda database: n_ep.drop_namespace(
                database=database,
                context=AuthzContext(client=None, settings=settings, token=None),
                id="bronze",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                resolver=door_resolver(settings),
                announcer=unfiled(NoopControlEmitter()),
                body=DropNamespaceRequest(behavior="Cascade"),
                uuids=NO_OBJECT_UUIDS,
            )
        )
    assert ns.calls == [], "the cascade ran despite a protected descendant"


def test_force_lets_a_cascade_through(tmp_path: Any) -> None:
    """The negative twin — force turns the protection lock on the subtree exactly as at the named rung."""
    from lance_namespace import DropNamespaceRequest

    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path)
    _stand(settings, "bronze$pages")
    _protect(settings, "table", "bronze$pages")
    ns: Any = _RecordingNamespace()
    _with_database(
        lambda database: n_ep.drop_namespace(
            database=database,
            context=AuthzContext(client=None, settings=settings, token=None),
            id="bronze",
            keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
            ns=ns,
            resolver=door_resolver(settings),
            announcer=unfiled(NoopControlEmitter()),
            body=DropNamespaceRequest(behavior="Cascade"),
            force=True,
            uuids=NO_OBJECT_UUIDS,
        )
    )
    assert "drop_namespace" in ns.calls


# ---------------------------------------------------------------- #96 the recoverable cascade


class _CascadableNamespace(_TrashableNamespace):
    """A two-level subtree — bronze → [pages, inner → [t2]] — enough shape to prove ordering.

    Every mutating call is recorded WITH its id (and drop_namespace with its behavior), because the
    defect under test is precisely WHICH native calls a cascade makes: the destructive one destroys
    children inside one `drop_namespace(cascade)`, the recoverable one must never issue it.
    """

    def list_tables(self, request: Any) -> Any:
        tables = {("bronze",): ["pages"], ("bronze", "inner"): ["t2"]}.get(tuple(request.id), [])
        return ListTablesResponse(tables=tables)

    def list_namespaces(self, request: Any) -> Any:
        children = ["inner"] if request.id == ["bronze"] else []
        return ListNamespacesResponse(namespaces=children)

    def describe_table(self, request: Any) -> Any:
        self.calls.append(f"describe_table:{'$'.join(request.id)}")
        return _RecordingNamespace.describe_table(self, request)

    def deregister_table(self, request: Any) -> Any:
        self.calls.append(f"deregister_table:{'$'.join(request.id)}")
        return DeregisterTableResponse(id=request.id, location=_location(request.id))

    def drop_namespace(self, request: Any) -> Any:
        self.calls.append(f"drop_namespace:{'$'.join(request.id)}:{(request.behavior or 'restrict').lower()}")
        return DropNamespaceResponse()

    def create_namespace(self, request: Any) -> Any:
        self.calls.append(f"create_namespace:{'$'.join(request.id)}:{(request.mode or 'create').lower()}")
        return CreateNamespaceResponse()


def _drop_namespace_cascade(settings: Settings, ns: Any, *, force: bool = False, purge: bool = False) -> Any:
    from lance_namespace import DropNamespaceRequest

    from catalog.api.v1.endpoints import namespaces as n_ep

    _stand(settings, "bronze$pages", "bronze$inner$t2")
    return _with_database(
        lambda database: n_ep.drop_namespace(
            database=database,
            context=AuthzContext(client=None, settings=settings, token=None),
            id="bronze",
            keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
            ns=ns,
            resolver=door_resolver(settings),
            announcer=unfiled(NoopControlEmitter()),
            body=DropNamespaceRequest(behavior="Cascade"),
            force=force,
            purge=purge,
            uuids=NO_OBJECT_UUIDS,
        )
    )


def test_a_recoverable_cascade_detaches_the_subtree_and_files_a_record_per_child(tmp_path: Any) -> None:
    """#96's whole content. A trash record pointing at bytes the native cascade deleted would be a
    lie, so with a grace period the cascade must never issue the destructive native call: tables are
    DEREGISTERED (bytes stay), namespaces emptied then dropped plainly, and every destroyed object —
    both tables, both namespaces — has a trash record undrop can act on."""
    from lakehouse.records import trash

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns)

    assert not any(c.endswith(":cascade") for c in ns.calls), "the destructive native cascade ran despite a grace period"
    assert "deregister_table:bronze$pages" in ns.calls
    assert "deregister_table:bronze$inner$t2" in ns.calls
    # Namespaces fall deepest-first, and only after every table is detached — each drop hits an
    # already-empty namespace (restrict semantics hold without relying on them).
    drops = [c for c in ns.calls if c.startswith("drop_namespace:")]
    assert drops == ["drop_namespace:bronze$inner:restrict", "drop_namespace:bronze:restrict"]
    assert ns.calls.index("deregister_table:bronze$inner$t2") < ns.calls.index(drops[0])

    filed = {(record.kind, record.id): record for record in trash.list_all(settings.registry_root, settings.storage_options())}
    assert sorted(filed) == [("namespace", "bronze"), ("namespace", "bronze$inner"), ("table", "bronze$inner$t2"), ("table", "bronze$pages")]
    assert filed[("table", "bronze$pages")].location == _location(["bronze", "pages"])
    # Each record is its object's, and names the cascade that filed it by the dropped namespace's uuid.
    assert {key: (record.uuid, record.cascade) for key, record in filed.items()} == {(kind, name): (_uuid(name), _uuid("bronze")) for kind, name in filed}


def test_cascade_purge_true_destroys_and_files_nothing(tmp_path: Any) -> None:
    """The explicit opt-out, same word as the table door: purge means destroy the bytes now, with no trash record.

    It destroys BOTTOM-UP rather than forwarding `behavior=Cascade`: the `dir` backend the chart runs
    does not implement the native cascade at all (#117). Which bytes a destroy deletes is pinned over moto
    (`tests/integration/test_moto_s3.py::test_a_destructive_drop_leaves_no_byte_of_the_table_at_its_location`).
    """
    from lakehouse.records import trash

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns, purge=True)
    assert "drop_namespace:bronze:restrict" in ns.calls  # the root, once every child is gone
    assert not any(c.endswith(":cascade") for c in ns.calls)
    # Each table's row goes by deregister, and a residue record lives only while its bytes are deleted ([[LH-532]]).
    assert trash.list_all(settings.registry_root, settings.storage_options()) == [], "a destructive cascade left a trash record behind it"


def test_namespace_undrop_rebuilds_the_whole_subtree(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plural undrop: namespaces shallowest-first, then every table re-registered at its old id
    from the RELATIVE location form (#75's dir-backend lesson), and the records cleared."""
    from catalog.api.v1.endpoints import namespaces as n_ep
    from lakehouse.records import trash

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns)
    ns.calls.clear()

    async def _undropped() -> None:
        async with opened_catalog_database() as database:
            await n_ep.undrop_namespace(
                id="bronze",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoopControlEmitter()),
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )

    asyncio.run(_undropped())

    creates = [c for c in ns.calls if c.startswith("create_namespace:")]
    assert creates == ["create_namespace:bronze:exist_ok", "create_namespace:bronze$inner:exist_ok"], "parents must exist before children"
    assert "register_table:bronze_pages.lance" in ns.calls
    assert "register_table:bronze_inner_t2.lance" in ns.calls
    assert ns.calls.index(creates[1]) < ns.calls.index("register_table:bronze_inner_t2.lance")
    assert trash.list_all(settings.registry_root, settings.storage_options()) == [], "a recovered record must be cleared"


def test_namespace_undrop_without_a_record_is_an_honest_404(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from lance_namespace import NamespaceNotFoundError

    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()  # structural stand-in, same as every door test here
    with pytest.raises(NamespaceNotFoundError, match="no recoverable drop"):
        asyncio.run(
            n_ep.undrop_namespace(
                id="bronze",
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoopControlEmitter()),
                resolver=_resolver(settings, ns, monkeypatch),
            )
        )


def test_namespace_tasks_reports_the_pending_expiry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline the owner is racing must be visible on the namespace rung too, with the uuid an undrop names it by."""
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    assert asyncio.run(n_ep.namespace_tasks(id="bronze", resolver=_resolver(settings, ns, monkeypatch))) == []
    _drop_namespace_cascade(settings, ns)
    entries = asyncio.run(n_ep.namespace_tasks(id="bronze", resolver=_resolver(settings, ns, monkeypatch)))
    assert [entry.uuid for entry in entries] == [_uuid("bronze")] and entries[0].expires_at, "the undrop deadline is invisible"


def test_trash_kinds_do_not_collide(tmp_path: Any) -> None:
    """A namespace and a table sharing a canonical id are separate trash records — same rule the
    protection store already pins."""
    from lakehouse.records import trash

    settings = _settings(tmp_path)
    so = settings.storage_options()
    trash.put(settings.registry_root, so, trash.make_record("bronze", uuid=_uuid("bronze"), location="s3://b/t", dropped_by="u", grace_days=7))
    assert trash.get(settings.registry_root, so, _uuid("bronze"), kind="namespace") is None
    assert trash.get(settings.registry_root, so, _uuid("bronze")) is not None


def test_the_protection_flag_is_readable_on_both_rungs(tmp_path: Any) -> None:
    """#123. The SET door shipped with no read at all — an operator could not arm-check, disarm-check,
    or audit protection; they discovered it by eating a 409. The GET returns the flag AND who armed it."""
    from catalog.api.v1.endpoints import namespaces as n_ep
    from catalog.api.v1.endpoints import tables as t_ep

    settings = _settings(tmp_path)
    so = settings.storage_options()
    ns: Any = _RecordingNamespace()
    _stand(settings, "db1$t", "db1$other")
    store = table_claims.claim_store(settings)
    protection.set_protection(
        settings.registry_root, so, protection.ProtectionRecord(kind="table", id="db1$t", uuid=_uuid("db1$t"), protected=True, set_by="user:alice")
    )

    read = asyncio.run(t_ep.get_table_protection("db1$t", table=table_claims.resolve(ns, store, ["db1", "t"]), settings=settings))
    assert (read.protected, read.set_by) == (True, "user:alice")
    unarmed = asyncio.run(t_ep.get_table_protection("db1$other", table=table_claims.resolve(ns, store, ["db1", "other"]), settings=settings))
    assert (unarmed.protected, unarmed.set_by) == (False, None)

    protection.set_protection(
        settings.registry_root, so, protection.ProtectionRecord(kind="namespace", id="bronze", uuid=_uuid("bronze"), protected=True, set_by="user:bob")
    )
    ns_read = asyncio.run(n_ep.get_namespace_protection(id="bronze", ns=ns, settings=settings, resolver=door_resolver(settings)))
    assert (ns_read.protected, ns_read.set_by) == (True, "user:bob")
