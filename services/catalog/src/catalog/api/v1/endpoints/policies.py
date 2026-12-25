"""The endpoints of the maintenance policies set on tables, namespaces and projects.

The router authorizes the table and namespace endpoints. It does not guard `/management/v1/project`, so each project
endpoint checks `can_administer` itself, describe included: the model gives `project` no relation for readers, and
OpenFGA refuses a check of a relation it does not know, which would answer everyone 503. On a project git declares, the
set and delete admit the declaring identity alone, and the describe admits it beside the administrators.
"""

import logging
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, InvalidInputError, LanceNamespace

from catalog.api.authz import decisions, door_gates, hierarchy, objects
from catalog.api.authz.context import AuthzContextDep
from catalog.api.declared import DECLARES_PROJECTS, admit_change, admit_read
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep, NamespaceDep, ResolvedTableDep, Resolver, ResolverDep, SettingsDep
from catalog.api.security import Caller, CurrentToken, actor_of
from catalog.core.identifiers import parse_identifier
from catalog.core.not_found import ProjectNotFoundError
from catalog.schemas import EffectivePolicy, PolicyDeleteResponse, PolicyKind, PolicyRequest, PolicyResponse, PolicyUnset, ProjectPoliciesResponse
from catalog.services import maintenance_policies as kept_policies
from catalog.services import projects as project_registry
from catalog.services import table_claims, warehouses
from catalog.services.owed_control import CatalogControl
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.naming import CONTROL_ID_RE
from lakehouse.records.governed_objects import hold_standing
from lakehouse.records.maintenance_policies import PolicyRecord, PolicySettings, governing_policy
from lakehouse.records.project_records import ProjectRecord


log = logging.getLogger(__name__)

table_router = APIRouter(prefix="/management/v1/table", tags=["policy"])
namespace_router = APIRouter(prefix="/management/v1/namespace", tags=["policy"])
project_router = APIRouter(prefix="/management/v1/project", tags=["policy"])
# The listing is a read of the `projects` collection; the singular prefix keeps the spec's `<object>/{id}/<action>` paths.
projects_router = APIRouter(prefix="/management/v1/projects", tags=["policy"])


def _record(
    kind: PolicyKind,
    canonical_id: str,
    body: PolicyRequest,
    *,
    existing: PolicyRecord | None,
    uuid: str | None,
    location: str | None = None,
    buckets: list[str] | None = None,
) -> PolicyRecord:
    """The record to write: `existing` with the fields `body` names applied.

    A field the body omits keeps its stored value, since a default over it would lift a `cleanup_enabled=False` legal
    hold. `existing` must be the policy the writing transaction holds locked.
    """
    stored = existing.stored() if existing is not None else {}
    merged: dict[str, object] = {field: value for field, value in stored.items() if field in PolicyRequest.model_fields}
    merged.update(body.model_dump(exclude_unset=True))
    for field, value in body.model_dump().items():
        merged.setdefault(field, value)
    return PolicyRecord.model_validate({**merged, "kind": kind, "id": canonical_id, "uuid": uuid, "location": location, "buckets": buckets or []})


def _kept_under(on: ProjectRecord | objects.GovernedObject) -> tuple[PolicyKind, str, str]:
    """The kind of an object's policy, the key it is kept under, and the object's name."""
    if isinstance(on, ProjectRecord):
        return "project", on.id, on.id
    return on.kind, on.uuid, fga_ids.canonical_object_id(on.segments)


async def _set(
    database: Database,
    control: CatalogControl,
    *,
    on: ProjectRecord | objects.GovernedObject,
    compose: Callable[[PolicyRecord | None], PolicyRecord],
    actor: str | None,
    announced: CatalogControlEvent,
) -> PolicyRecord:
    """Write the policy `compose` makes of the one kept, and announce and log a change of it.

    The announcement is owed in the policy's own transaction. That transaction holds the object's row, so no policy is
    written for an object that has ended. `on` is the object as the caller was admitted on it.

    Raises:
        ProjectNotFoundError: The project ended while its policy was set.
        ConcurrentModificationError: The table or namespace ended while its policy was set, the project passed between git
            and its doors, or the policy kept changing under the set (409, code 14).
    """
    kind, key, name = _kept_under(on)
    async with database.writing() as session:
        if isinstance(on, ProjectRecord):
            await project_registry.require_held(session, on.id, judged=on)
        elif not await hold_standing(session, UUID(key)):
            raise ConcurrentModificationError(f"{kind} {name} ended while its policy was set; nothing was set")
        record, changed = await kept_policies.keep_policy(session, kind, key=key, compose=compose, actor=actor)
        if not changed:
            return record
        owed = await control.owe(session, announced)
    log.info("maintenance_policy_set", extra={"kind": kind, "id": record.id})
    await control.send(owed)
    return record


def _response(record: PolicyRecord) -> PolicyResponse:
    return PolicyResponse.model_validate({**record.stored(), "set": True})


async def _describe(database: Database, *, kind: PolicyKind, key: str, canonical: str, uuid: str | None) -> PolicyResponse | PolicyUnset:
    """The policy kept under `key`, or `PolicyUnset`; the caller must have established that the object exists."""
    async with database.reading() as session:
        record = await kept_policies.read_policy(session, kind, key)
    return _described(record, kind=kind, canonical=canonical, uuid=uuid)


def _described(record: PolicyRecord | None, *, kind: PolicyKind, canonical: str, uuid: str | None) -> PolicyResponse | PolicyUnset:
    """The answer for an object now named `canonical`, whose own policy is `record`."""
    if record is None:
        return PolicyUnset(kind=kind, id=canonical, uuid=uuid, set=False)
    # The record keeps the name its object had when the policy was set.
    return _response(record.model_copy(update={"id": canonical}))


async def _delete(database: Database, control: CatalogControl, token: Caller | None, *, on: ProjectRecord | objects.GovernedObject) -> PolicyDeleteResponse:
    """Remove the policy on an object, if any, with its announcement in the same transaction.

    `on` is the object as the caller was admitted on it.
    """
    kind, key, name = _kept_under(on)
    deleted = await control.named(
        CatalogControlEvent(
            action="policy_deleted",
            object_type="policy",
            object_id=f"{kind}:{key}",
            object_name=None if kind == "project" else name,
            actor=actor_of(token),
            extra={"kind": kind},
        )
    )
    async with database.writing() as session:
        if isinstance(on, ProjectRecord):
            await project_registry.require_held(session, on.id, judged=on)
        removed = await kept_policies.forget_policy(session, kind, key)
        owed = await control.owe(session, deleted) if removed else None
    if removed:
        log.info("maintenance_policy_deleted", extra={"kind": kind, "id": name})
    await control.send(owed)
    return PolicyDeleteResponse(status="deleted", kind=kind, id=name)


@table_router.post("/{id}/policy/set", response_model_exclude_none=True)
async def set_table_policy(
    *,
    id: str,  # noqa: ARG001
    body: PolicyRequest,
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> PolicyResponse:
    """Set the table's maintenance policy; a field the body omits keeps the value it has.

    Asks `can_drop` on the table, since a policy decides which versions are deleted. A table that ends meanwhile answers
    409 (code 14).
    """
    canonical = fga_ids.canonical_object_id(table.segments)
    table_uuid = table.require_uuid()
    announced = await control.named(
        CatalogControlEvent(
            action="policy_set",
            object_type="policy",
            object_id=fga_ids.table_object(table_uuid),
            object_name=canonical,
            actor=actor_of(token),
            extra={"kind": "table"},
        )
    )
    record = await _set(
        database,
        control,
        on=objects.GovernedObject(kind="table", segments=table.segments, uuid=table_uuid),
        compose=lambda stored: _record("table", canonical, body, existing=stored, uuid=table_uuid, location=str(table.location)),
        actor=actor_of(token),
        announced=announced,
    )
    return _response(record)


@table_router.post("/{id}/policy/describe", response_model_exclude_none=True)
async def describe_table_policy(
    *,
    id: str,  # noqa: ARG001
    table: ResolvedTableDep,
    database: DatabaseDep,
    resolver: ResolverDep,
    settings: SettingsDep,
) -> PolicyResponse | PolicyUnset:
    """The table's maintenance policy, or `set: false` when it has none, and what governs the table now.

    That is its own policy, else its nearest namespace's, else its project's, else the estate's defaults. Asks
    `can_get_metadata` on the table.
    """
    uuid = table.require_uuid()
    canonical = fga_ids.canonical_object_id(table.segments)
    namespace_uuids = await resolver.ancestor_uuids(table.segments)
    async with database.reading() as session:
        policy = await governing_policy(session, table_uuid=uuid, namespace_uuids=namespace_uuids, location=str(table.location))
    # A table's own policy governs it whenever it has one, so a policy of any other kind means it has none.
    own = policy if policy is not None and policy.kind == "table" else None
    effective = _effective(policy, table=canonical, default=timedelta(days=settings.erasure_cleanup_window_days))
    return _described(own, kind="table", canonical=canonical, uuid=uuid).model_copy(update={"effective": effective})


def _effective(policy: PolicyRecord | None, *, table: str, default: timedelta) -> EffectivePolicy:
    """What `policy`, the one governing `table`, makes maintenance do with it; `default` is the estate's retention."""
    kept = PolicySettings() if policy is None else policy.settings
    age = kept.age_bound(default=default)
    values = kept.model_dump() | {"retention_days": None if age is None else age.days}
    named = {} if policy is None else {"kind": policy.kind, "id": table if policy.kind == "table" else policy.id}
    return EffectivePolicy.model_validate(values | named)


@table_router.post("/{id}/policy/delete", response_model_exclude_none=True)
async def delete_table_policy(
    *,
    id: str,  # noqa: ARG001
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> PolicyDeleteResponse:
    """Remove the table's maintenance policy; a table with none answers the same. Asks `can_drop` on the table."""
    return await _delete(database, control, token, on=objects.GovernedObject(kind="table", segments=table.segments, uuid=table.require_uuid()))


@namespace_router.post("/{id}/policy/set", response_model_exclude_none=True)
async def set_namespace_policy(
    *, id: str, body: PolicyRequest, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> PolicyResponse:
    """Set the namespace's maintenance policy, for every table under it at any depth.

    A field the body omits keeps the value it has. A table's own policy, or a nearer namespace's, applies instead of
    this one. Asks `can_delete` on the namespace; one that ends meanwhile answers 409 (code 14), and the root is
    refused 403.
    """
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.hold_a_namespace_row(ns, namespace, database=database)
    canonical = fga_ids.canonical_object_id(namespace.segments)
    announced = await control.named(
        CatalogControlEvent(
            action="policy_set",
            object_type="policy",
            object_id=fga_ids.namespace_object(namespace.uuid),
            object_name=canonical,
            actor=actor_of(token),
            extra={"kind": "namespace"},
        )
    )
    record = await _set(
        database,
        control,
        on=namespace,
        compose=lambda stored: _record("namespace", canonical, body, existing=stored, uuid=namespace.uuid),
        actor=actor_of(token),
        announced=announced,
    )
    return _response(record)


@namespace_router.post("/{id}/policy/describe", response_model_exclude_none=True)
async def describe_namespace_policy(*, id: str, ns: NamespaceDep, database: DatabaseDep, resolver: ResolverDep) -> PolicyResponse | PolicyUnset:
    """The namespace's maintenance policy, or `set: false` when it has none. Asks `can_get_metadata` on the namespace."""
    namespace = await _namespace(id, resolver, ns)
    return await _describe(database, kind="namespace", key=namespace.uuid, canonical=fga_ids.canonical_object_id(namespace.segments), uuid=namespace.uuid)


@namespace_router.post("/{id}/policy/delete", response_model_exclude_none=True)
async def delete_namespace_policy(
    *, id: str, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> PolicyDeleteResponse:
    """Remove the namespace's maintenance policy; one with none answers the same. Asks `can_delete` on the namespace."""
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.require_namespace_as_identified(ns, namespace)
    return await _delete(database, control, token, on=namespace)


async def _namespace(id: str, resolver: Resolver, ns: LanceNamespace) -> objects.GovernedObject:
    """The namespace `id` names, with the uuid its policy is kept under; the root is refused."""
    segments = parse_identifier(id)
    if not segments:
        raise InvalidInputError("a policy needs a concrete namespace, not the root")
    return await objects.identify_namespace(resolver, ns, segments)


def _validated_project(id: str) -> str:
    if not CONTROL_ID_RE.match(id):
        raise InvalidInputError(f"invalid project id {id!r}: must match {CONTROL_ID_RE.pattern}")
    return id


async def _project_whose_policy_changes(id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The project, for a caller who may change its maintenance policy.

    That is a caller with `can_administer` on it or, while git declares it, only the identity that applies the
    declaration (ADR 0235).

    Raises:
        InvalidInputError: The id is malformed.
        PermissionDeniedError: The caller does not administer the project, or git declares it.
        ProjectNotFoundError: The caller was admitted, and the project does not exist.
    """
    project = _validated_project(id)
    record = await hierarchy.standing_project(database, project)
    obj = fga_ids.project_object(project)

    async def administers() -> None:
        await door_gates.require_relation(context, relation="can_administer", obj=obj)

    await admit_change(context, manager=None if record is None else record.managed_by, obj=obj, verb=DECLARES_PROJECTS, at_its_door=administers)
    if record is None:
        raise ProjectNotFoundError(f"project not found: {project}")
    return record


ChangeableProjectDep = Annotated[ProjectRecord, Depends(_project_whose_policy_changes)]


@project_router.post("/{id}/policy/set", response_model_exclude_none=True)
async def set_project_policy(
    *,
    id: str,  # noqa: ARG001
    body: PolicyRequest,
    record: ChangeableProjectDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> PolicyResponse:
    """Set the project's maintenance policy, for every table that no table or namespace policy governs.

    It covers every warehouse of the project, those made later included, so it may be set before the first one. A field the
    body omits keeps the value it has.

    Asks `can_administer` on the project. While git declares the project, only a caller with `can_declare_projects` on the
    estate may set it, and its admins are refused 403 (code 15). A malformed project id is refused 400 (code 13), and a
    project that does not exist 404 to a caller who was admitted.
    """
    project = record.id
    async with database.reading() as session:
        held = (await warehouses.warehouses_of(session, [project])).get(project, [])
    buckets = sorted({r.bucket for r in held if not r.is_deactivated})
    announced = CatalogControlEvent(
        action="policy_set",
        object_type="policy",
        object_id=fga_ids.project_object(project),
        actor=actor_of(context.token),
        extra={"kind": "project", "buckets": buckets},
    )
    policy = await _set(
        database,
        control,
        on=record,
        compose=lambda stored: _record("project", project, body, existing=stored, uuid=None, buckets=buckets),
        actor=actor_of(context.token),
        announced=announced,
    )
    return _response(policy)


@project_router.post("/{id}/policy/describe", response_model_exclude_none=True)
async def describe_project_policy(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> PolicyResponse | PolicyUnset:
    """The project's maintenance policy, or `set: false` when it has none.

    Asks `can_administer` on the project; to a caller who holds it, a project that does not exist answers 404. The identity
    that applies git's declaration reads the policy of a project git declares.
    """
    project = _validated_project(id)
    standing = partial(hierarchy.standing_project, database, project)
    obj = fga_ids.project_object(project)
    doors = [decisions.Right(relation="can_administer", obj=obj)]
    await admit_read(context, obj=obj, doors=doors, verb=DECLARES_PROJECTS, standing=standing)
    if await standing() is None:
        raise ProjectNotFoundError(f"project not found: {project}")
    return await _describe(database, kind="project", key=project, canonical=project, uuid=None)


@project_router.post("/{id}/policy/delete", response_model_exclude_none=True)
async def delete_project_policy(
    *,
    id: str,  # noqa: ARG001
    record: ChangeableProjectDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> PolicyDeleteResponse:
    """Remove the project's maintenance policy; a project with none answers the same.

    Asks `can_administer` on the project. While git declares the project, only a caller with `can_declare_projects` on the
    estate may remove it, and its admins are refused 403 (code 15). A project that does not exist answers 404 to a caller
    who was admitted.
    """
    return await _delete(database, control, context.token, on=record)


def _named_now(database: Database, records: list[PolicyRecord]) -> list[PolicyRecord]:
    """Each record, a table's under the name the table has now and without those whose table is gone; blocking."""
    tables = [record for record in records if record.kind == "table" and record.location]
    names = table_claims.names_now(database, [table_claims.TableRecord(location=record.location or "", uuid=str(record.uuid)) for record in tables])
    renamed = {id(record): name for record, name in zip(tables, names, strict=True)}
    named = (record if record.kind != "table" else _with_name(record, renamed.get(id(record))) for record in records)
    return [record for record in named if record is not None]


def _with_name(record: PolicyRecord, name: str | None) -> PolicyRecord | None:
    return None if name is None else record.model_copy(update={"id": name})


@projects_router.get("/{id}/policies", response_model_exclude_none=True)
async def list_project_policies(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectPoliciesResponse:
    """Every maintenance policy set on the project and on the tables and namespaces of its warehouses.

    Deactivated warehouses are included, and a table is listed under the name it has now. Asks `can_administer` on the
    project.
    """
    project = _validated_project(id)
    await door_gates.require_relation(context, relation="can_administer", obj=fga_ids.project_object(project))
    async with database.reading() as session:
        mine = (await warehouses.warehouses_of(session, [project])).get(project, [])
        warehouse_ids = sorted({r.id for r in mine})
        records = await kept_policies.policies_of_project(session, project, warehouse_ids=warehouse_ids)
    buckets = sorted({r.bucket for r in mine})
    named = sorted(await run_in_threadpool(_named_now, database, records), key=lambda r: (r.kind, r.id))
    log.info("maintenance_policies_listed", extra={"project": project, "policies": len(named), "buckets": len(buckets), "warehouses": len(warehouse_ids)})
    return ProjectPoliciesResponse(project=project, buckets=buckets, warehouses=warehouse_ids, policies=[_response(r) for r in named])
