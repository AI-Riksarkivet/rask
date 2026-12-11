"""The estate-admin FGA administration doors (``/management/v1/access``, endpoints/access_admin.py).

Drives the handlers directly (the estate gate is a router dependency, held where the route runs it) against a real
OpenFGA store of the test's own (root conftest ``openfga_store``): what a read, list, expand, check or simulate answers is
the pinned server's answer on the bundled model, and a write is read back from the store. The model-true write
validation (only directly-assignable relations; a derived ``can_*`` write must never reach OpenFGA, where its 400 would
be swallowed as idempotent success) runs against the real compiled model.json. An outage leg, and the legs that pin
what the door hands the store when the store could not refuse it, replace the ``ep.fga_reads`` / ``ep.fga_writes``
wrapper. The read door's filters are pinned in
``services/catalog/tests/test_the_tuple_browser_answers_only_a_filter_openfga_reads.py``.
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
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.governed import fga_model, fga_provision, fga_reads
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import governed_settings
from tests.control_emitter_double import ControlEmitterDouble


#: A table, another table and a namespace as OpenFGA holds them, by the uuid the catalog minted ([[LH-524]]).
TABLE = "table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d01"
OTHER_TABLE = "table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d02"
NAMESPACE = "namespace:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d03"
#: The request's resolver, which a uuid object never reaches: only a name is resolved (``ep._held_object``).
_RESOLVER: Any = object()


@pytest.fixture(autouse=True)
def unnamed(monkeypatch: pytest.MonkeyPatch) -> None:
    """No object holds a name: the names are read off the catalog's own index, pinned against a real catalog by
    ``services/catalog/tests/test_the_estate_admins_access_doors_take_an_object_by_name.py``."""
    monkeypatch.setattr(ep.object_names, "current_names", lambda _settings, _database, _objects, **_roots: {})


def _door[R](door: Callable[..., Awaitable[R]]) -> Callable[..., Awaitable[R]]:
    """``door`` as its route calls it: handed the catalog's database, opened on the loop the call runs on."""

    async def called(**kwargs: Any) -> R:  # noqa: ANN401 — the door's own keywords
        async with opened_catalog_database() as database:
            return await door(database=database, **kwargs)

    return called


def _settings() -> Settings:
    return governed_settings(fga_root_object="warehouse:lance_catalog")


def _fga_client(stub: Any = None) -> Any:  # noqa: ANN401 — a door's injected OpenFgaClient, or a leg's own double
    """The client a door is handed on a leg that never reaches OpenFGA: a refusal before the call, or a leg that
    replaces the ``ep.fga_reads`` / ``ep.fga_writes`` wrapper it would call."""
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
    """Write ``body`` at the door while the authorization store does not answer."""

    async def _down(_client: Any, _tuples: list[Any], **_kw: Any) -> None:  # noqa: ANN401 — the client and the tuples the door hands on
        raise ServiceUnavailableError("authorization service unavailable")

    monkeypatch.setattr(ep.fga_writes, "write_tuples", _down)
    asyncio.run(
        partial(ep.write_access_tuple, resolver=_RESOLVER, settings=_settings())(
            client=_fga_client(), announcer=unfiled(NoopControlEmitter()), token=person("root_admin"), body=NamedAccessTuple.model_validate(body.model_dump())
        )
    )


@pytest.mark.parametrize(
    ("user", "deleted"),
    [
        pytest.param("role:acme#assignee", "role:acme#assignee", id="a-userset-passes-verbatim"),
        pytest.param("user:dex~alice@corp", "user:dex~alice%40corp", id="a-principal-is-the-user-it-is"),
        pytest.param("user:CiQ1c2VyLTESBWxvY2Fs", "user:CiQ1c2VyLTESBWxvY2Fs", id="a-stored-id-naming-no-principal-is-revoked-as-stored"),
    ],
)
def test_a_delete_removes_the_tuple_as_the_store_holds_it(rec: _AuditRecorder, openfga_store: Any, user: str, deleted: str) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """A revoke reaches the tuple it names, including a grant to an id no principal forms ([[LH-063]])."""
    kept = ("user:dex~carol", "writer", NAMESPACE)
    openfga_store.write((deleted, "writer", NAMESPACE), kept)
    body = NamedAccessTuple(user=user, relation="writer", object=NAMESPACE)

    _on(
        openfga_store,
        lambda client: partial(ep.delete_access_tuple, resolver=_RESOLVER)(
            client=client, announcer=unfiled(NoopControlEmitter()), token=person("root_admin"), body=body
        ),
    )

    assert openfga_store.tuples() == {kept}
    assert rec.calls == []  # the library owns the success row, as on the write path


def test_write_outage_audits_failure_and_raises(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    body = AccessTuple(user="dex~alice", relation="reader", object=TABLE)
    with pytest.raises(ServiceUnavailableError):
        _refused_by_an_outage(monkeypatch, body)
    assert rec.calls[0][:2] == ("access_tuple_write", "failure")


# ── control-plane emission: raw tuple mutations must tick the live cursor ─────────────────────────────
#
# The control feed documents that GRANTS move it, and the per-object grant surface (access.py) emits —
# so the raw-tuple path staying silent made /management/v1/access/tuples the one grant door live surfaces could
# not see. These pin the emission (and that an outage emits NOTHING — a change that did not happen must
# never be announced).


def test_a_write_stores_the_tuple_and_announces_the_grant(rec: _AuditRecorder, openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    emitter = ControlEmitterDouble()
    body = NamedAccessTuple(user="dex~alice", relation="reader", object=TABLE)

    _on(
        openfga_store,
        lambda client: partial(ep.write_access_tuple, resolver=_RESOLVER, settings=_settings())(
            client=client, announcer=unfiled(emitter), token=person("root_admin"), body=body
        ),
    )

    assert openfga_store.tuples() == {("user:dex~alice", "reader", TABLE)}
    [event] = emitter.events
    assert (event.action, event.object_type, event.object_id) == ("grant_added", "grant", TABLE)
    assert event.actor == "user:dex~root_admin"
    assert event.extra == {"relation": "reader", "subject": "user:dex~alice"}
    # `fga_writes.write_tuples` audits the success for every write site, so the door adds no row of its own.
    assert rec.calls == []


_WRITE_DOOR = partial(ep.write_access_tuple, settings=_settings())


@pytest.mark.parametrize(
    ("door", "body", "refusal", "denied"),
    [
        # can_read_data is DEFINED on table but not directly assignable — OpenFGA would 400 it with the same
        # error class the idempotent-duplicate handling swallows, so it must never leave this process.
        pytest.param(_WRITE_DOOR, AccessTuple(user="dex~alice", relation="can_read_data", object=TABLE), InvalidInputError, [], id="a-derived-can-relation"),
        # The declaring identity's role on the root is git's: a holder made here would pass the lock on what git declares.
        pytest.param(
            _WRITE_DOOR,
            AccessTuple(user="dex~alice", relation="operator", object="warehouse:lance_catalog"),
            PermissionDeniedError,
            ["managed_by_git"],
            id="the-role-git-names",
        ),
        # The record of a tuple migration is the catalog boot's: one written here would skip the migration on this store.
        pytest.param(
            _WRITE_DOOR,
            AccessTuple(user="tuple_migration:2026-12-03-lineage-account-leaves", relation="tuple_migration", object="estate:rask"),
            PermissionDeniedError,
            ["catalog_bookkeeping"],
            id="a-record-of-a-tuple-migration-written",
        ),
        pytest.param(
            ep.delete_access_tuple,
            NamedAccessTuple(user="tuple_migration:2026-12-03-lineage-account-leaves", relation="tuple_migration", object="estate:rask"),
            PermissionDeniedError,
            ["catalog_bookkeeping"],
            id="a-record-of-a-tuple-migration-deleted",
        ),
    ],
)
def test_the_raw_tuple_doors_refuse_what_no_caller_may_name(
    rec: _AuditRecorder, door: Callable[..., Awaitable[AccessTuple]], body: AccessTuple, refusal: type[Exception], denied: list[str]
) -> None:
    """A refusal of the door's own policy leaves the denial row every refused request leaves; a malformed tuple leaves none."""
    with pytest.raises(refusal, match=body.relation):
        asyncio.run(door(resolver=_RESOLVER, client=_fga_client(), announcer=unfiled(NoopControlEmitter()), token=None, body=body))
    assert [(action, outcome, fields["relation"], fields["reason"]) for action, outcome, fields in rec.calls] == [
        ("authz", "deny", body.relation, reason) for reason in denied
    ]


def test_write_rejects_unknown_type_and_bare_object(rec: _AuditRecorder) -> None:
    for bad in ("gizmo:x", "table", "table:"):
        with pytest.raises(InvalidInputError):
            asyncio.run(
                ep.write_access_tuple(
                    resolver=_RESOLVER,
                    settings=_settings(),
                    client=_fga_client(),
                    announcer=unfiled(NoopControlEmitter()),
                    token=None,
                    body=AccessTuple(user="dex~alice", relation="reader", object=bad),
                )
            )


# ── the model + check surfaces ────────────────────────────────────────────────────────────────────────


def test_model_returns_the_checked_in_dsl_and_the_id_the_catalog_checks_against(rec: _AuditRecorder, openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    response = _on(openfga_store, lambda client: ep.get_access_model(client=client))
    assert response.authorization_model_id == openfga_store.model_id
    assert response.dsl == fga_model.load_model_dsl() and "type table" in response.dsl


def _on(store: Any, call: Callable[[Any], Awaitable[Any]]) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore and the door's answer
    """Run ``call`` with an OpenFGA client on ``store``, a store of the test's own on the pinned server."""

    async def _run() -> Any:  # noqa: ANN401 — the door's answer
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client:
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
    """The verdict is the real model's for the subject as the store holds it: a principal key becomes its one user once
    and a role's userset is asked as given (a second ``user:`` prefix, the 2026-07-20 double-prefix regression, names
    nobody and answers false for everyone), and the verdict echoes the exact tuple probed."""
    openfga_store.write(("user:dex~alice", "writer", NAMESPACE), ("role:r1#assignee", "writer", NAMESPACE))
    body = AccessCheckBody(user=subject, relation="writer", object=NAMESPACE)

    response = _on(
        openfga_store, lambda client: _door(ep.check_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert response.allowed is allowed
    assert (response.checked.user, response.checked.relation) == (checked, "writer")
    assert rec.calls == [("access_simulate", "success", {"subject": "dex~root_admin", "resource": NAMESPACE})]


def test_check_rejects_a_phantom_relation(rec: _AuditRecorder) -> None:
    # A relation the compiled model does not define would be an OpenFGA 400 → 503 for the caller; it must
    # be a clean 400 here instead (the test_fga_model_contract posture).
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
#
# These three exist because the tuple browser structurally cannot answer the questions an operator
# actually asks. Read needs an object type per call and returns only STORED tuples, so "what can alice
# reach" meant one audited read per model type and still missed every derived grant; and nothing at all
# could say WHY a grant resolves. Each is gated, model-validated and audited exactly like its siblings —
# these pin that, because a surface that discloses the whole estate's ACLs without an audit row is worse
# than one that does not exist.


@pytest.mark.parametrize(
    "granted",
    [pytest.param(2, id="a-whole-answer"), pytest.param(fga_reads.LIST_OBJECTS_SERVER_CAP + 1, id="past-the-servers-ceiling")],
)
def test_list_objects_qualifies_a_bare_subject_and_says_when_openfga_cut_the_answer(
    rec: _AuditRecorder,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    granted: int,
) -> None:
    """A principal key is asked as its one user, and an answer the server cut at its ListObjects ceiling says so: a reach
    review that reads a cut answer as whole is wrong ([[LH-576]]). The estate gate is a router dependency, held where
    the route runs it."""
    tables = [f"table:t{index:05d}" for index in range(granted)]
    openfga_store.write(*[("user:dex~alice", "reader", table) for table in tables])
    body = AccessListObjectsRequest(user="dex~alice", relation="can_read_data", type="table")

    response = _on(openfga_store, lambda client: _door(ep.list_access_objects)(settings=_settings(), client=client, token=person("root_admin"), body=body))

    cut = granted > fga_reads.LIST_OBJECTS_SERVER_CAP
    assert (response.user, response.type, response.truncated) == ("user:dex~alice", "table", cut)
    assert len(response.objects) == (fga_reads.LIST_OBJECTS_SERVER_CAP if cut else granted)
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
    ("held", "asked", "answered", "cut"),
    [
        pytest.param(
            [("user:dex~alice", "reader", TABLE)],
            AccessListUsersRequest(object=TABLE, relation="can_read_data"),
            ["user:dex~alice"],
            False,
            id="a-whole-answer",
        ),
        pytest.param(
            [(f"user:dex~u{index:05d}", "reader", TABLE) for index in range(fga_reads.LIST_USERS_SERVER_CAP + 1)],
            AccessListUsersRequest(object=TABLE, relation="can_read_data"),
            None,
            True,
            id="past-the-servers-ceiling",
        ),
        pytest.param(
            [("role:stewards#assignee", "classifier", NAMESPACE), ("user:dex~alice", "classifier", NAMESPACE)],
            AccessListUsersRequest(object=NAMESPACE, relation="classifier", user_type="role", user_relation="assignee"),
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
    answered: list[str] | None,
    cut: bool,
) -> None:
    """The subjects are the real model's for the filter asked, users by default and a role's userset when named, and an
    answer the server cut at its ListUsers ceiling says so: ListUsers has no pagination, and an under-reported access
    review must never read as a complete one."""
    openfga_store.write(*held)

    response = _on(
        openfga_store,
        lambda client: _door(ep.list_access_users)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=asked),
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
    """The derivation of a derived rung is the real model's, followed through its computed usersets down to the grant
    that answers it, and the depth asked is the depth recorded."""
    openfga_store.write(("user:dex~alice", "reader", TABLE))
    body = AccessExpandRequest(object=TABLE, relation="can_read_data", depth=3)

    response = _on(
        openfga_store, lambda client: _door(ep.expand_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert response.depth == 3
    assert response.tree is not None
    tree = response.tree.model_dump(exclude_none=True)
    assert tree["leaf"]["computed"] == f"{TABLE}#reader_effective"
    reader, from_writer, _ = tree["leaf"]["expanded"][0]["union"]
    assert reader["leaf"]["expanded"] == [{"name": f"{TABLE}#reader", "leaf": {"users": ["user:dex~alice"]}}]
    # The third level is where the depth asked ends the walk: the writer rungs below it are marked, not followed.
    assert [branch["leaf"]["continues"] for branch in from_writer["leaf"]["expanded"][0]["union"]] == [True, True, True]
    assert rec.calls[0][:2] == ("access_expand", "success")


def test_expand_clamps_depth_to_the_library_ceiling(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def _fake(_client: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(ep.fga_reads, "expand_tree", _fake)
    # The request model caps at 6 too, but the handler must not depend on that: a caller reaching the
    # function directly (or a later schema loosening) still cannot ask for an unbounded fan-out.
    response = asyncio.run(
        _door(ep.expand_access)(
            resolver=_RESOLVER,
            settings=_settings(),
            client=_fga_client(),
            token=None,
            body=AccessExpandRequest.model_construct(object=TABLE, relation="reader", depth=9999),
        )
    )
    assert seen["max_depth"] == fga_reads.MAX_EXPAND_TREE_DEPTH
    assert response.depth == fga_reads.MAX_EXPAND_TREE_DEPTH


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
    """`allowed` alone cannot be acted on — a no-op grant and an unlocking grant both answer true — so the door answers the
    real model's verdict today (`baseline`, no hypothesis in play) beside the one with the hypothetical grant held. The
    hypothetical is qualified the same way a real write would qualify it."""
    if held:
        openfga_store.write(*held)
    body = AccessSimulateRequest(user="dex~alice", relation="can_read_data", object=TABLE, hypothetical=[hypothetical])

    response = _on(
        openfga_store, lambda client: _door(ep.simulate_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=body)
    )

    assert (response.baseline, response.allowed) == verdicts
    assert response.checked.user == "user:dex~alice"  # resolved, echoed — never the bare input
    assert response.hypothetical[0].user == f"user:{hypothetical.user}"
    assert rec.calls[0][:2] == ("access_simulate_hypothetical", "success")


def test_simulate_rejects_a_hypothesis_it_would_refuse_to_write(rec: _AuditRecorder) -> None:
    """A hypothetical must clear the SAME validation a real write clears.

    Simulating a grant this API would refuse to perform describes a world that cannot be reached — a
    derived `can_*` is computed by the model and is not assignable, so answering "yes, that would work"
    is worse than refusing.
    """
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


def test_simulate_outage_audits_failure_and_raises(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(_client: Any, **_kwargs: Any) -> bool:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(ep.fga_reads, "check_fga_user", _down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(
            _door(ep.simulate_access)(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                token=person("root_admin"),
                body=AccessSimulateRequest(user="dex~alice", relation="reader", object=TABLE),
            )
        )
    assert rec.calls[0][:2] == ("access_simulate_hypothetical", "failure")


@pytest.mark.parametrize(
    ("granted", "allowed"),
    [
        pytest.param(timedelta(hours=-1), True, id="inside-its-window"),
        pytest.param(timedelta(hours=-5), False, id="past-its-window"),
    ],
)
def test_a_time_boxed_grant_is_honoured_until_its_window_ends(rec: _AuditRecorder, openfga_store: Any, granted: timedelta, allowed: bool) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """A grant written with a four-hour window answers a check the catalog makes at its own clock: no revoke ends it."""
    grant_time = (datetime.now(UTC) + granted).isoformat().replace("+00:00", "Z")
    grant = NamedAccessTuple(
        user="dex~alice",
        relation="writer",
        object=NAMESPACE,
        condition=TupleCondition(name="non_expired_grant", context={"grant_time": grant_time, "grant_duration": "4h"}),
    )

    async def granted_then_checked(client: Any) -> Any:  # noqa: ANN401 — the OpenFGA client and the door's answer
        await ep.write_access_tuple(
            resolver=_RESOLVER, settings=_settings(), client=client, announcer=unfiled(NoopControlEmitter()), token=person("root_admin"), body=grant
        )
        check = AccessCheckBody(user="dex~alice", relation="writer", object=NAMESPACE)
        return await _door(ep.check_access)(resolver=_RESOLVER, settings=_settings(), client=client, token=person("root_admin"), body=check)

    assert _on(openfga_store, granted_then_checked).allowed is allowed


@pytest.mark.parametrize("obj", ["warehouse:acme", NAMESPACE, TABLE], ids=["warehouse", "namespace", "table"])
@pytest.mark.parametrize("relation", ["owner", "manage_grants", "pass_grants"])
def test_ownership_and_grant_authority_take_no_time_boxed_grant(rec: _AuditRecorder, obj: str, relation: str) -> None:
    """An owner that expires leaves an object nobody can list or drop, and an expired grant authority leaves grants
    nobody can revoke, so each of these rungs refuses the condition at the door, before OpenFGA would."""
    grant = AccessTuple(
        user="dex~alice", relation=relation, object=obj, condition=TupleCondition(name="non_expired_grant", context={"grant_time": "x", "grant_duration": "1h"})
    )

    with pytest.raises(InvalidInputError, match="non_expired_grant"):
        asyncio.run(
            ep.write_access_tuple(
                resolver=_RESOLVER, settings=_settings(), client=_fga_client(), announcer=unfiled(NoopControlEmitter()), token=None, body=grant
            )
        )


def test_an_unknown_condition_is_a_clean_400(rec: _AuditRecorder) -> None:
    with pytest.raises(InvalidInputError, match="never_expires"):
        asyncio.run(
            ep.write_access_tuple(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                announcer=unfiled(NoopControlEmitter()),
                token=None,
                body=AccessTuple(user="dex~alice", relation="writer", object=NAMESPACE, condition=TupleCondition(name="never_expires")),
            )
        )


def test_a_condition_missing_a_parameter_is_a_clean_400(rec: _AuditRecorder) -> None:
    # An absent CEL operand does not evaluate false — it ERRORS. Catching it at write time makes the
    # grant fail now, instead of turning every later check on the object into a 503.
    with pytest.raises(InvalidInputError, match="grant_duration"):
        asyncio.run(
            ep.write_access_tuple(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                announcer=unfiled(NoopControlEmitter()),
                token=None,
                body=AccessTuple(
                    user="dex~alice",
                    relation="writer",
                    object=NAMESPACE,
                    condition=TupleCondition(name="non_expired_grant", context={"grant_time": "2026-07-29T09:00:00Z"}),
                ),
            )
        )


def _clock_pinned_grant() -> AccessTuple:
    """A time-boxed grant whose caller also supplied the CHECK's clock, pinned inside the window."""
    return AccessTuple(
        user="dex~alice",
        relation="writer",
        object=NAMESPACE,
        condition=TupleCondition(
            name="non_expired_grant",
            context={"grant_time": "2026-07-29T09:00:00Z", "grant_duration": "4h", "current_time": "2026-07-29T10:00:00Z"},
        ),
    )


def test_a_caller_supplied_clock_is_refused_on_a_write(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """`current_time` is the CHECK's clock. OpenFGA evaluates a parameter stored on the tuple over the one
    the check sends (pinned in `model.fga.yaml`), so a clock written onto the grant freezes 'now' inside
    the window and the grant never lapses: whoever writes the tuple, not the window, decides its expiry."""
    written: list[Any] = []

    async def _fake_write(_client: Any, tuples: list[Any], **_kw: Any) -> None:
        written.extend(tuples)

    monkeypatch.setattr(ep.fga_writes, "write_tuples", _fake_write)
    with pytest.raises(InvalidInputError, match="cannot carry current_time on the tuple"):
        asyncio.run(
            ep.write_access_tuple(
                resolver=_RESOLVER,
                settings=_settings(),
                client=_fga_client(),
                announcer=unfiled(NoopControlEmitter()),
                token=person("root_admin"),
                body=_clock_pinned_grant(),
            )
        )
    assert written == []


def test_a_simulated_hypothesis_cannot_carry_a_clock_either(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """A contextual tuple is evaluated exactly like a stored one, so a pinned clock would answer "yes" for
    a grant this API refuses to write — the simulation would describe a world that cannot be reached."""
    checks: list[dict[str, Any]] = []

    async def _fake_check(_client: Any, **kwargs: Any) -> bool:
        checks.append(kwargs)
        return True

    monkeypatch.setattr(ep.fga_reads, "check_fga_user", _fake_check)
    body = AccessSimulateRequest(user="dex~alice", relation="writer", object=NAMESPACE, hypothetical=[_clock_pinned_grant()])
    with pytest.raises(InvalidInputError, match="cannot carry current_time on the tuple"):
        asyncio.run(_door(ep.simulate_access)(resolver=_RESOLVER, settings=_settings(), client=_fga_client(), token=None, body=body))
    assert checks == []


def test_a_grant_carrying_a_clock_can_still_be_revoked(rec: _AuditRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal guards what OpenFGA will EVALUATE. A delete names the tuple by key, and the read door
    echoes a stored condition verbatim — so a pinned grant that reached the store by any other path must
    stay revocable with the very body the Inspector sends back, or the one grant that never expires is
    also the one grant this door cannot remove."""
    written: list[Any] = []

    async def _fake_delete(_client: Any, tuples: list[Any], **_kw: Any) -> None:  # noqa: ANN401 — the client and the tuples the door hands on
        written.extend(tuples)

    monkeypatch.setattr(ep.fga_writes, "delete_tuples", _fake_delete)
    response = asyncio.run(
        partial(ep.delete_access_tuple, resolver=_RESOLVER)(
            client=_fga_client(),
            announcer=unfiled(NoopControlEmitter()),
            token=person("root_admin"),
            body=NamedAccessTuple.model_validate(_clock_pinned_grant().model_dump()),
        )
    )
    assert [(t.user, t.relation, t.object) for t in written] == [("user:dex~alice", "writer", NAMESPACE)]
    assert response.object == NAMESPACE
