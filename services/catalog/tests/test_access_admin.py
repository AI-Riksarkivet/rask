"""The estate admin's doors onto OpenFGA (`/management/v1/access`).

The handlers are called directly, so the estate gate, a router dependency, does not run here. They act on a real OpenFGA
store of the test's own; only an outage, or a write the store itself would accept, is staged with a double.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from lance_namespace import (
    InvalidInputError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from unfiled_announcer import unfiled

from catalog.api.v1.endpoints import access_admin as ep
from catalog.core.config import Settings
from catalog.schemas import (
    AccessCheckBody,
    AccessExpandRequest,
    AccessListObjectsRequest,
    AccessListUsersRequest,
    AccessSimulateRequest,
    AccessTuple,
    NamedAccessTuple,
    TupleCondition,
)
from catalog.services.owed_control import NoControl
from lakehouse.governed import fga_model, fga_provision, fga_reads
from lakehouse.governed.fga_resilience import DEFAULT_LIST_DEADLINE_SECONDS
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import governed_settings


#: Objects as OpenFGA holds them, by the uuid the catalog minted.
TABLE = "table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d01"
OTHER_TABLE = "table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d02"
NAMESPACE = "namespace:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d03"
#: A condition carrying the CHECK's clock, pinned inside the grant's window.
_CLOCK_PINNED = TupleCondition(
    name="non_expired_grant", context={"grant_time": "2026-07-29T09:00:00Z", "grant_duration": "4h", "current_time": "2026-07-29T10:00:00Z"}
)
#: The request's resolver, which an object given by uuid never reaches, since only a name is resolved.
_RESOLVER: Any = object()
#: The real lookup, for the test of what it finds.
_CURRENT_NAMES = ep.object_names.current_names


@pytest.fixture(autouse=True)
def unnamed(monkeypatch: pytest.MonkeyPatch) -> None:
    """No object holds a name, so no answer needs the catalog's own index."""
    monkeypatch.setattr(ep.object_names, "current_names", lambda _settings, _database, _objects, **_roots: {})


def _door[R](door: Callable[..., Awaitable[R]]) -> Callable[..., Awaitable[R]]:
    """`door` as its route calls it, with the catalog's database opened on the loop the call runs on."""

    async def called(**kwargs: Any) -> R:  # noqa: ANN401 — the door's own keywords
        async with opened_catalog_database() as database:
            return await door(database=database, **kwargs)

    return called


def _settings() -> Settings:
    return governed_settings()


#: A listing deadline every real answer outlasts.
_PASSED_DEADLINE = 1e-6


def _fga_client(stub: Any = None) -> Any:  # noqa: ANN401 — a door's injected OpenFgaClient, or a leg's own double
    """The client a door is handed where the call never reaches OpenFGA."""
    return stub if stub is not None else object()


class _AuditRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, action: str, outcome: str, **fields: Any) -> None:
        self.calls.append((action, outcome, fields))


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> _AuditRecorder:
    recorder = _AuditRecorder()
    monkeypatch.setattr(ep, "audit", recorder)
    return recorder


# ── pagination ───────────────────────────────────────────────────────────────


def test_a_tuple_read_pages_by_the_stores_own_token(rec: _AuditRecorder, openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    held = {("user:dex~alice", "reader", TABLE), ("user:dex~bob", "reader", TABLE)}
    openfga_store.write(*held)

    def page(continuation: str | None) -> Any:  # noqa: ANN401 — the door's answer
        return _on(
            openfga_store,
            lambda client: _door(ep.read_access_tuples)(
                resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), object=TABLE, page_size=1, continuation=continuation
            ),
        )

    first = page(None)
    second = page(first.continuation)

    assert [len(first.tuples), len(second.tuples)] == [1, 1]
    assert {(row.user, row.relation, row.object) for row in (*first.tuples, *second.tuples)} == held


# ── tuple write/delete: model-true validation + the access_grant audit pattern ────────────────────────


def _refused_by_an_outage(monkeypatch: pytest.MonkeyPatch, body: AccessTuple) -> None:
    """Write `body` at the door while OpenFGA does not answer."""

    async def _absent(_client: Any, _tuple: Any) -> bool:  # noqa: ANN401 — the client and the tuple the door hands on
        return False

    async def _down(_client: Any, _tuples: list[Any], **_kw: Any) -> None:  # noqa: ANN401 — the client and the tuples the door hands on
        raise ServiceUnavailableError("authorization service unavailable")

    monkeypatch.setattr(ep.fga_writes, "is_stored", _absent)
    monkeypatch.setattr(ep.fga_writes, "write_tuples", _down)
    asyncio.run(
        _door(ep.write_access_tuple)(
            resolver=_RESOLVER,
            settings=_settings(),
            client=_fga_client(),
            announcer=unfiled(NoControl()),
            token=person("root_admin"),
            body=NamedAccessTuple.model_validate(body.model_dump()),
        )
    )


@pytest.mark.parametrize(
    ("user", "deleted", "condition"),
    [
        pytest.param("role:acme#assignee", "role:acme#assignee", None, id="a-userset-passes-verbatim"),
        pytest.param("user:dex~alice@corp", "user:dex~alice%40corp", None, id="a-principal-is-the-user-it-is"),
        pytest.param("user:CiQ1c2VyLTESBWxvY2Fs", "user:CiQ1c2VyLTESBWxvY2Fs", None, id="a-stored-id-naming-no-principal-is-revoked-as-stored"),
        # The browser answers a stored condition as it stands, so a delete accepts the clock a write refuses.
        pytest.param("user:dex~alice", "user:dex~alice", _CLOCK_PINNED, id="a-grant-carrying-a-clock"),
    ],
)
def test_a_delete_removes_the_tuple_as_the_store_holds_it(
    rec: _AuditRecorder, openfga_store: Any, user: str, deleted: str, condition: TupleCondition | None
) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """A revoke reaches the tuple it names, including a grant to an id no principal forms."""
    kept = ("user:dex~carol", "writer", NAMESPACE)
    openfga_store.write((deleted, "writer", NAMESPACE), kept)
    body = NamedAccessTuple(user=user, relation="writer", object=NAMESPACE, condition=condition)

    _on(
        openfga_store,
        lambda client: _DELETE_DOOR(resolver=_RESOLVER, client=client, announcer=unfiled(NoControl()), token=person("root_admin"), body=body),
    )

    assert openfga_store.tuples() == {kept}
    assert rec.calls == []  # `fga_writes` audits the success, so the door adds no row of its own


def test_write_outage_audits_failure_and_raises(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    body = AccessTuple(user="dex~alice", relation="curator", object="classification:pii")
    with pytest.raises(ServiceUnavailableError):
        _refused_by_an_outage(monkeypatch, body)
    assert rec.calls[0][:2] == ("access_tuple_write", "failure")


# ── what a write announces ─────────────────────────────


def test_a_tuple_written_and_deleted_is_announced_with_the_name_of_its_object(
    rec: _AuditRecorder,
    administered: Any,  # noqa: ANN401 — the catalog conftest's governed catalog and its control emitter double
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table and a namespace given by uuid are announced with the name each has now, and an object that is its own name with none."""
    monkeypatch.setattr(ep.object_names, "current_names", _CURRENT_NAMES)
    catalog, emitter = administered
    assert catalog.create_in_the_estate("root", "db").status_code == 200
    catalog.create_table("root", "lance_catalog$db$t")
    names = {
        catalog.ESTATE: None,
        f"namespace:{catalog.uuid('namespace', 'lance_catalog$db', 'root')}": "lance_catalog$db",
        f"table:{catalog.uuid('table', 'lance_catalog$db$t', 'root')}": "lance_catalog$db$t",
    }
    grants = [{"user": "dex~alice", "relation": "reader", "object": obj} for obj in names]
    before = catalog.store.tuples()
    emitter.events.clear()

    for grant in grants:
        catalog.ok("/management/v1/access/tuples", "root", json=grant)
    written = catalog.store.tuples() - before
    revoked = [catalog.client.request("DELETE", "/management/v1/access/tuples", json=grant, headers=catalog.bearer("root")) for grant in grants]

    assert written == {("user:dex~alice", "reader", obj) for obj in names}
    assert ([answer.status_code for answer in revoked], catalog.store.tuples()) == ([200] * len(names), before)
    assert [(event.action, event.object_type, event.object_id, event.object_name) for event in emitter.events] == [
        (action, "grant", obj, name) for action in ("grant_added", "grant_revoked") for obj, name in names.items()
    ]
    assert {event.actor for event in emitter.events} == {"user:dex~root"}
    assert [event.extra for event in emitter.events] == [{"relation": "reader", "subject": "user:dex~alice"}] * len(emitter.events)
    assert rec.calls == []


_WRITE_DOOR = partial(_door(ep.write_access_tuple), settings=_settings())
_DELETE_DOOR = partial(_door(ep.delete_access_tuple), settings=_settings())


@pytest.mark.parametrize(
    ("door", "body", "refusal", "named", "denied"),
    [
        # A derived relation: OpenFGA's 400 for it has the same class as a duplicate's, which the writer swallows as success.
        pytest.param(
            _WRITE_DOOR,
            AccessTuple(user="dex~alice", relation="can_read_data", object=TABLE),
            InvalidInputError,
            "can_read_data",
            [],
            id="a-derived-can-relation",
        ),
        # The declaring identity's role on the root is git's: a holder made here would pass the lock on what git declares.
        pytest.param(
            _WRITE_DOOR,
            AccessTuple(user="dex~alice", relation="operator", object="estate:rask"),
            PermissionDeniedError,
            "operator",
            ["managed_by_git"],
            id="the-role-git-names",
        ),
        # The record of a tuple migration is the catalog boot's: one written here would skip the migration on this store.
        pytest.param(
            _WRITE_DOOR,
            AccessTuple(user="tuple_migration:2026-12-03-lineage-account-leaves", relation="tuple_migration", object="estate:rask"),
            PermissionDeniedError,
            "tuple_migration",
            ["catalog_bookkeeping"],
            id="a-record-of-a-tuple-migration-written",
        ),
        pytest.param(
            _DELETE_DOOR,
            NamedAccessTuple(user="tuple_migration:2026-12-03-lineage-account-leaves", relation="tuple_migration", object="estate:rask"),
            PermissionDeniedError,
            "tuple_migration",
            ["catalog_bookkeeping"],
            id="a-record-of-a-tuple-migration-deleted",
        ),
        *(
            pytest.param(_WRITE_DOOR, AccessTuple(user="dex~alice", relation="reader", object=obj), InvalidInputError, named, [], id=case)
            for obj, named, case in (
                ("gizmo:x", "'gizmo' is not a type", "a-type-the-model-lacks"),
                ("table", "must be '<type>:<id>'", "an-object-with-no-id"),
                ("table:", "must be '<type>:<id>'", "an-object-with-an-empty-id"),
            )
        ),
        # An absent CEL operand does not evaluate false, it errors, so a grant missing one would turn every later check on the
        # object into a 503.
        *(
            pytest.param(
                _WRITE_DOOR, AccessTuple(user="dex~alice", relation="writer", object=NAMESPACE, condition=condition), InvalidInputError, named, [], id=case
            )
            for condition, named, case in (
                (TupleCondition(name="never_expires"), "never_expires", "a-condition-the-model-lacks"),
                (
                    TupleCondition(name="non_expired_grant", context={"grant_time": "2026-07-29T09:00:00Z"}),
                    "needs grant_duration",
                    "a-condition-missing-a-parameter",
                ),
            )
        ),
    ],
)
def test_the_raw_tuple_doors_refuse_what_no_caller_may_name(
    rec: _AuditRecorder, door: Callable[..., Awaitable[AccessTuple]], body: AccessTuple, refusal: type[Exception], named: str, denied: list[str]
) -> None:
    """A refusal of the door's own policy leaves the denial row every refused request leaves; a malformed tuple leaves none."""
    with pytest.raises(refusal, match=named):
        asyncio.run(door(resolver=_RESOLVER, client=_fga_client(), announcer=unfiled(NoControl()), token=None, body=body))
    assert [(action, outcome, fields["relation"], fields["reason"]) for action, outcome, fields in rec.calls] == [
        ("authz", "deny", body.relation, reason) for reason in denied
    ]


# ── the model + check surfaces ────────────────────────────────────────────────────────────────────────


def test_model_returns_the_checked_in_dsl_and_the_id_the_catalog_checks_against(rec: _AuditRecorder, openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    response = _on(openfga_store, lambda client: ep.get_access_model(client=client))
    assert response.authorization_model_id == openfga_store.model_id
    assert response.dsl == fga_model.load_model_dsl() and "type table" in response.dsl


def _on(store: Any, call: Callable[[Any], Awaitable[Any]], *, deadline: float = DEFAULT_LIST_DEADLINE_SECONDS) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore and the door's answer
    """Run `call` with a client on `store`, whose OpenFGA stops a listing at `deadline` seconds."""

    async def _run() -> Any:  # noqa: ANN401 — the door's answer
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None, list_deadline_seconds=deadline) as client:
            return await call(client)

    return asyncio.run(_run())


@pytest.mark.parametrize(
    ("subject", "checked", "allowed"),
    [
        pytest.param("dex~alice", "user:dex~alice", True, id="the-subject-the-tuple-names"),
        pytest.param("dex~bob", "user:dex~bob", False, id="another"),
        pytest.param("role:r1#assignee", "role:r1#assignee", True, id="a-role-userset-as-given"),
    ],
)
def test_check_probes_any_defined_relation_with_qualified_subject(  # noqa: PLR0913 — the case and the fixtures it reads
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    subject: str,
    checked: str,
    allowed: bool,
) -> None:
    """A principal key is qualified as `user:` once and a userset is asked as given: a second `user:` prefix names nobody and
    answers false for everyone."""
    openfga_store.write(("user:dex~alice", "writer", NAMESPACE), ("role:r1#assignee", "writer", NAMESPACE))
    body = AccessCheckBody(user=subject, relation="writer", object=NAMESPACE)

    response = _on(
        openfga_store, lambda client: _door(ep.check_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert response.allowed is allowed
    assert (response.checked.user, response.checked.relation) == (checked, "writer")
    asked = {"subject": "dex~root_admin", "resource": NAMESPACE, "grantee": checked, "relation": "writer"}
    assert rec.calls == [("access_simulate", "success", {**asked, "allowed": allowed})]


def test_check_rejects_a_phantom_relation(rec: _AuditRecorder) -> None:
    # OpenFGA's own 400 for an undefined relation would reach the caller as a 503.
    with pytest.raises(InvalidInputError, match="can_fly"):
        asyncio.run(
            _door(ep.check_access)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=None,
                body=AccessCheckBody(user="dex~alice", relation="can_fly", object=TABLE),
            )
        )


# ── the derivation surfaces: list-objects / list-users / expand ───────────────────────────────────────


@pytest.mark.parametrize(
    ("granted", "deadline", "cut"),
    [
        pytest.param(2, DEFAULT_LIST_DEADLINE_SECONDS, False, id="a-whole-answer"),
        pytest.param(fga_reads.LIST_OBJECTS_SERVER_CAP + 1, DEFAULT_LIST_DEADLINE_SECONDS, True, id="past-the-servers-ceiling"),
        pytest.param(2, _PASSED_DEADLINE, True, id="past-the-servers-deadline"),
    ],
)
def test_list_objects_qualifies_a_bare_subject_and_says_when_openfga_cut_the_answer(
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    granted: int,
    deadline: float,
    cut: bool,
) -> None:
    """An answer the server cut at its ListObjects ceiling or deadline says so, so a review does not read it as whole."""
    tables = [f"table:t{index:05d}" for index in range(granted)]
    openfga_store.write(*[("user:dex~alice", "reader", table) for table in tables])
    body = AccessListObjectsRequest(user="dex~alice", relation="can_read_data", type="table")

    response = _on(
        openfga_store,
        lambda client: _door(ep.list_access_objects)(settings=_settings(), client=client, token=person("root_admin"), body=body),
        deadline=deadline,
    )

    assert (response.user, response.type, response.truncated) == ("user:dex~alice", "table", cut)
    assert len(response.objects) == min(granted, fga_reads.LIST_OBJECTS_SERVER_CAP)
    assert set(response.objects) <= set(tables)
    assert rec.calls[0][:2] == ("access_list_objects", "success")
    assert rec.calls[0][2]["delivered"] == len(response.objects)


def test_list_objects_rejects_an_unknown_type_and_a_phantom_relation(rec: _AuditRecorder) -> None:
    with pytest.raises(InvalidInputError, match="dragon"):
        asyncio.run(
            _door(ep.list_access_objects)(
                settings=_settings(), client=_fga_client(), token=None, body=AccessListObjectsRequest(user="dex~alice", relation="reader", type="dragon")
            )
        )
    with pytest.raises(InvalidInputError, match="can_fly"):
        asyncio.run(
            _door(ep.list_access_objects)(
                settings=_settings(), client=_fga_client(), token=None, body=AccessListObjectsRequest(user="dex~alice", relation="can_fly", type="table")
            )
        )


def test_list_objects_outage_audits_failure_and_raises(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(_client: Any, **_kwargs: Any) -> list[str]:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(ep.fga_reads, "list_fga_user_objects", _down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(
            _door(ep.list_access_objects)(
                settings=_settings(),
                client=_fga_client(),
                token=person("root_admin"),
                body=AccessListObjectsRequest(user="dex~alice", relation="can_read_data", type="table"),
            )
        )
    assert rec.calls[0][:2] == ("access_list_objects", "failure")


@pytest.mark.parametrize(
    ("held", "asked", "deadline", "answered", "cut"),
    [
        pytest.param(
            [("user:dex~alice", "reader", TABLE)],
            AccessListUsersRequest(object=TABLE, relation="can_read_data"),
            DEFAULT_LIST_DEADLINE_SECONDS,
            ["user:dex~alice"],
            False,
            id="a-whole-answer",
        ),
        pytest.param(
            [(f"user:dex~u{index:05d}", "reader", TABLE) for index in range(fga_reads.LIST_USERS_SERVER_CAP + 1)],
            AccessListUsersRequest(object=TABLE, relation="can_read_data"),
            DEFAULT_LIST_DEADLINE_SECONDS,
            None,
            True,
            id="past-the-servers-ceiling",
        ),
        pytest.param(
            [("user:dex~alice", "reader", TABLE)],
            AccessListUsersRequest(object=TABLE, relation="can_read_data"),
            _PASSED_DEADLINE,
            ["user:dex~alice"],
            True,
            id="past-the-servers-deadline",
        ),
        pytest.param(
            [("role:stewards#assignee", "classifier", NAMESPACE), ("user:dex~alice", "classifier", NAMESPACE)],
            AccessListUsersRequest(object=NAMESPACE, relation="classifier", user_type="role", user_relation="assignee"),
            DEFAULT_LIST_DEADLINE_SECONDS,
            ["role:stewards#assignee"],
            False,
            id="a-userset-filter",
        ),
    ],
)
def test_list_users_answers_the_subjects_the_filter_names_and_says_when_openfga_cut_the_answer(  # noqa: PLR0913 — the case and the fixtures it reads
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    held: list[tuple[str, str, str]],
    asked: AccessListUsersRequest,
    deadline: float,
    answered: list[str] | None,
    cut: bool,
) -> None:
    """The filter is users unless a userset is named. ListUsers has no pagination, so a cut answer must say it is cut."""
    openfga_store.write(*held)

    response = _on(
        openfga_store,
        lambda client: _door(ep.list_access_users)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=asked),
        deadline=deadline,
    )

    assert response.truncated is cut
    if answered is None:
        assert len(response.users) == fga_reads.LIST_USERS_SERVER_CAP
    else:
        assert response.users == answered
    assert rec.calls[0][:2] == ("access_list_users", "success")


def test_list_users_rejects_a_phantom_subject_filter(rec: _AuditRecorder) -> None:
    with pytest.raises(InvalidInputError, match="dragon"):
        asyncio.run(
            _door(ep.list_access_users)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=None,
                body=AccessListUsersRequest(object=TABLE, relation="reader", user_type="dragon"),
            )
        )
    with pytest.raises(InvalidInputError, match="can_fly"):
        asyncio.run(
            _door(ep.list_access_users)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=None,
                body=AccessListUsersRequest(object=TABLE, relation="reader", user_type="role", user_relation="can_fly"),
            )
        )


def test_expand_returns_the_tree_and_records_the_depth(
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
) -> None:
    """A derived rung is followed through its computed usersets down to the grant that answers it."""
    openfga_store.write(("user:dex~alice", "reader", TABLE), (NAMESPACE, "parent", TABLE))
    body = AccessExpandRequest(object=TABLE, relation="can_read_data", depth=3)

    response = _on(
        openfga_store, lambda client: _door(ep.expand_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert response.depth == 3
    assert response.tree is not None
    tree = response.tree.model_dump(exclude_none=True)
    assert tree["leaf"]["computed"] == f"{TABLE}#reader_effective"
    reader, *_, from_parent = tree["leaf"]["expanded"][0]["union"]
    assert reader["leaf"]["expanded"] == [{"name": f"{TABLE}#reader", "leaf": {"users": ["user:dex~alice"]}}]
    # The third level is where the depth asked ends the walk: what the parent's rung leads to is marked, not followed.
    assert [branch["leaf"]["continues"] for branch in from_parent["leaf"]["expanded"][0]["union"]] == [True] * 5
    assert rec.calls[0][:2] == ("access_expand", "success")


def test_expand_outage_audits_failure_and_raises(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(_client: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(ep.fga_reads, "expand_tree", _down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(
            _door(ep.expand_access)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=person("root_admin"),
                body=AccessExpandRequest(object=TABLE, relation="reader"),
            )
        )
    assert rec.calls[0][:2] == ("access_expand", "failure")


def test_expand_rejects_a_phantom_relation(rec: _AuditRecorder) -> None:
    with pytest.raises(InvalidInputError, match="can_fly"):
        asyncio.run(
            _door(ep.expand_access)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=None,
                body=AccessExpandRequest(object=TABLE, relation="can_fly"),
            )
        )


@pytest.mark.parametrize(
    ("held", "hypothetical", "verdicts"),
    [
        pytest.param([], AccessTuple(user="dex~alice", relation="reader", object=TABLE), (False, True), id="a-grant-that-unlocks"),
        pytest.param([("user:dex~alice", "reader", TABLE)], AccessTuple(user="dex~bob", relation="reader", object=TABLE), (True, True), id="a-no-op-grant"),
        pytest.param([], AccessTuple(user="dex~alice", relation="reader", object=OTHER_TABLE), (False, False), id="a-grant-elsewhere"),
    ],
)
def test_simulate_returns_the_delta_not_just_the_verdict(
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    held: list[tuple[str, str, str]],
    hypothetical: AccessTuple,
    verdicts: tuple[bool, bool],
) -> None:
    """A grant that changes nothing and one that unlocks both answer `allowed`, so the door answers today's verdict
    (`baseline`) beside the one with the hypothetical grant held."""
    if held:
        openfga_store.write(*held)
    body = AccessSimulateRequest(user="dex~alice", relation="can_read_data", object=TABLE, hypothetical=[hypothetical])

    response = _on(
        openfga_store, lambda client: _door(ep.simulate_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert (response.baseline, response.allowed) == verdicts
    assert response.checked.user == "user:dex~alice"
    assert response.hypothetical[0].user == f"user:{hypothetical.user}"
    asked = {"subject": "dex~root_admin", "resource": TABLE, "grantee": "user:dex~alice", "relation": "can_read_data"}
    assert rec.calls == [("access_simulate_hypothetical", "success", {**asked, "allowed": verdicts[1], "hypotheticals": 1})]


def test_simulate_rejects_a_hypothesis_it_would_refuse_to_write(rec: _AuditRecorder) -> None:
    """A hypothetical grant passes the validation a real write does: a derived `can_*` is not assignable."""
    with pytest.raises(InvalidInputError, match="can_read_data"):
        asyncio.run(
            _door(ep.simulate_access)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=None,
                body=AccessSimulateRequest(
                    user="dex~alice",
                    relation="reader",
                    object=TABLE,
                    hypothetical=[AccessTuple(user="dex~alice", relation="can_read_data", object=TABLE)],
                ),
            )
        )


@pytest.mark.parametrize(
    ("door", "body", "action"),
    [
        pytest.param(ep.check_access, AccessCheckBody(user="dex~alice", relation="reader", object=TABLE), "access_simulate", id="check"),
        pytest.param(
            ep.simulate_access, AccessSimulateRequest(user="dex~alice", relation="reader", object=TABLE), "access_simulate_hypothetical", id="simulate"
        ),
    ],
)
def test_an_outage_of_a_check_audits_the_question_as_failed_and_raises(
    rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch, door: Callable[..., Any], body: AccessCheckBody | AccessSimulateRequest, action: str
) -> None:
    async def _down(_client: Any, **_kwargs: Any) -> bool:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(ep.fga_reads, "check_fga_user", _down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(_door(door)(resolver=_RESOLVER, settings=_settings(), client=_fga_client(), token=person("root_admin"), body=body))
    asked = {"subject": "dex~root_admin", "resource": TABLE, "grantee": "user:dex~alice", "relation": "reader"}
    assert rec.calls == [(action, "failure", {**asked, "reason": "authz_unavailable"})]


@pytest.mark.parametrize(
    ("granted", "allowed"),
    [
        pytest.param(timedelta(hours=-1), True, id="inside-its-window"),
        pytest.param(timedelta(hours=-5), False, id="past-its-window"),
    ],
)
def test_a_time_boxed_grant_is_honoured_until_its_window_ends(administered: Any, granted: timedelta, allowed: bool) -> None:  # noqa: ANN401 — the catalog conftest's governed catalog
    """A four-hour grant lapses by the catalog's clock at the check; no revoke ends it."""
    catalog, _ = administered
    grant_time = (datetime.now(UTC) + granted).isoformat().replace("+00:00", "Z")
    window = {"name": "non_expired_grant", "context": {"grant_time": grant_time, "grant_duration": "4h"}}
    grant = {"user": "dex~alice", "relation": "writer", "object": catalog.ESTATE}
    catalog.ok("/management/v1/access/tuples", "root", json={**grant, "condition": window})

    assert catalog.ok("/management/v1/access/check", "root", json=grant)["allowed"] is allowed


@pytest.mark.parametrize(
    ("clock", "answer"),
    [
        pytest.param("2026-07-29T10:00:00Z", (200, True, None, []), id="inside-the-window"),
        pytest.param("2026-07-29T14:00:00Z", (200, False, None, []), id="past-the-window"),
        pytest.param("not-a-time", (400, None, 13, ["body.context.current_time"]), id="no-time"),
        pytest.param("2026-07-29T10:00:00", (400, None, 13, ["body.context.current_time"]), id="no-offset"),
    ],
)
def test_a_check_is_answered_at_the_clock_its_caller_names(administered: Any, clock: str, answer: tuple[object, ...]) -> None:  # noqa: ANN401 — the catalog conftest's governed catalog
    """OpenFGA reads the clock only where a condition applies and refuses one it cannot parse, so the door reads it first.
    The context also names a parameter no condition declares, which changes no answer."""
    catalog, _ = administered
    check = {"user": catalog.person("alice"), "relation": "writer", "object": catalog.ESTATE}
    window = {"name": "non_expired_grant", "context": {"grant_time": "2026-07-29T09:00:00Z", "grant_duration": "4h"}}
    doors, bearer = "/management/v1/access", catalog.bearer("root")
    assert catalog.client.post(f"{doors}/tuples", json={**check, "condition": window}, headers=bearer).status_code == 200

    checked = catalog.client.post(f"{doors}/check", json={**check, "context": {"current_time": clock, "undeclared": {"n": 1}}}, headers=bearer)

    body = checked.json()
    assert (checked.status_code, body.get("allowed"), body.get("code"), [error["field"] for error in body.get("errors", [])]) == answer
    assert clock not in checked.text


@pytest.mark.parametrize("obj", ["warehouse:acme", NAMESPACE, TABLE], ids=["warehouse", "namespace", "table"])
@pytest.mark.parametrize("relation", ["owner", "manage_grants", "pass_grants"])
def test_ownership_and_grant_authority_take_no_time_boxed_grant(rec: _AuditRecorder, obj: str, relation: str) -> None:
    """An owner that expires leaves an object nobody can drop, and an expired grant authority leaves grants nobody can revoke."""
    grant = AccessTuple(
        user="dex~alice", relation=relation, object=obj, condition=TupleCondition(name="non_expired_grant", context={"grant_time": "x", "grant_duration": "1h"})
    )

    with pytest.raises(InvalidInputError, match="non_expired_grant"):
        asyncio.run(
            _door(ep.write_access_tuple)(resolver=_RESOLVER, settings=_settings(), client=_fga_client(), announcer=unfiled(NoControl()), token=None, body=grant)
        )


def _clock_pinned_grant() -> AccessTuple:
    """A time-boxed grant that also carries the check's clock, pinned inside the window."""
    return AccessTuple(user="dex~alice", relation="writer", object=NAMESPACE, condition=_CLOCK_PINNED)


def test_a_caller_supplied_clock_is_refused_on_a_write(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenFGA prefers a parameter stored on the tuple over the one the check sends, so a `current_time` written onto a grant
    freezes the clock inside the window and the grant never lapses."""
    written: list[Any] = []

    async def _fake_write(_client: Any, tuples: list[Any], **_kw: Any) -> None:
        written.extend(tuples)

    monkeypatch.setattr(ep.fga_writes, "write_tuples", _fake_write)
    with pytest.raises(InvalidInputError, match="cannot carry current_time on the tuple"):
        asyncio.run(
            _door(ep.write_access_tuple)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                announcer=unfiled(NoControl()),
                token=person("root_admin"),
                body=_clock_pinned_grant(),
            )
        )
    assert written == []


def test_a_simulated_hypothesis_cannot_carry_a_clock_either(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """A contextual tuple is evaluated like a stored one, so a pinned clock would answer yes for a grant the API refuses to write."""
    checks: list[dict[str, Any]] = []

    async def _fake_check(_client: Any, **kwargs: Any) -> bool:
        checks.append(kwargs)
        return True

    monkeypatch.setattr(ep.fga_reads, "check_fga_user", _fake_check)
    body = AccessSimulateRequest(user="dex~alice", relation="writer", object=NAMESPACE, hypothetical=[_clock_pinned_grant()])
    with pytest.raises(InvalidInputError, match="cannot carry current_time on the tuple"):
        asyncio.run(_door(ep.simulate_access)(resolver=_RESOLVER, settings=_settings(), client=_fga_client(), token=None, body=body))
    assert checks == []
