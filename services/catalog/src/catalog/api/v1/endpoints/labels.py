"""The endpoints of the labels a project defines and of their attachment to its tables and namespaces (ADR 0211).

A label authorizes nothing. The router authorizes the table and namespace endpoints but not the project ones, so each
project endpoint checks its caller itself.
"""

import logging
from collections.abc import Sequence
from typing import Annotated, Final, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from lance_namespace import InvalidInputError, LanceNamespace, PermissionDeniedError

from catalog.api.authz import decisions, door_gates, hierarchy, objects, visible_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep, NamespaceDep, ResolvedTableDep, Resolver, ResolverDep
from catalog.api.security import Caller, CurrentToken, actor_of
from catalog.core.identifiers import parse_identifier
from catalog.core.not_found import ProjectNotFoundError
from catalog.schemas import (
    LabelDefinition,
    LabelDefinitionRequest,
    LabelledObjectsResponse,
    LabelScope,
    ObjectLabelsResponse,
    RemoveLabelRequest,
    SetLabelRequest,
)
from catalog.services import object_labels
from catalog.services import projects as project_registry
from catalog.services.owed_control import CatalogControl, owe_control
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlAction
from lakehouse.governed import fga_ids
from lakehouse.naming import CONTROL_ID_RE


log = logging.getLogger(__name__)

table_router = APIRouter(prefix="/management/v1/table", tags=["labels"])
namespace_router = APIRouter(prefix="/management/v1/namespace", tags=["labels"])
projects_router = APIRouter(prefix="/management/v1/projects", tags=["labels"])


def _object(kind: LabelScope, uuid: str) -> str:
    """The OpenFGA object a labelled table or namespace is held by."""
    return fga_ids.table_object(uuid) if kind == "table" else fga_ids.namespace_object(uuid)


#: The control actions that announce an attachment and a removal, by the kind of object labelled.
_LABELLED: Final[frozendict[LabelScope, tuple[ControlAction, ControlAction]]] = frozendict(
    {
        "table": ("table_labelled", "table_unlabelled"),
        "namespace": ("namespace_labelled", "namespace_unlabelled"),
    }
)


async def _project_of(resolver: Resolver, segments: Sequence[str]) -> str:
    """The project of the warehouse the named object lies in.

    Raises:
        InvalidInputError: No project owns the warehouse, so no project's labels can reach the object.
    """
    project = await resolver.project_of(segments[0])
    if project is None:
        raise InvalidInputError(f"{fga_ids.canonical_object_id(list(segments))} lies in no project's warehouse, so no project's labels apply to it")
    return project


async def _describe(database: Database, resolver: Resolver, *, kind: LabelScope, segments: Sequence[str], uuid: str) -> ObjectLabelsResponse:
    """The object's labels, and the labels its project defines for its kind."""
    project = await _project_of(resolver, segments)
    async with database.reading() as session:
        carried = (await object_labels.labels_of(session, project, [UUID(uuid)])).get(UUID(uuid), object_labels.Carried())
        defined = await object_labels.definitions(session, project)
    return carried.answer(kind, id=fga_ids.canonical_object_id(list(segments)), uuid=uuid, available=[d for d in defined if kind in d.scope])


async def _set(
    database: Database,
    control: CatalogControl,
    *,
    resolver: Resolver,
    token: Caller | None,
    body: SetLabelRequest,
    kind: LabelScope,
    segments: Sequence[str],
    uuid: str,
) -> ObjectLabelsResponse:
    """Attach a label to the object, and announce a change in the same transaction.

    The object's row is held for the write, and its labels are deleted with the row when the object ends, so no label
    outlives its object. A rename or a drop to the trash keeps the row and its labels.
    """
    project = await _project_of(resolver, segments)
    canonical = fga_ids.canonical_object_id(list(segments))
    labelled, _ = _LABELLED[kind]
    # Named before the transaction opens, since naming reads the store.
    announced = await control.named(
        CatalogControlEvent(action=labelled, object_type=kind, object_id=_object(kind, uuid), object_name=canonical, actor=actor_of(token))
    )
    async with database.writing() as session:
        attached = await object_labels.set_label(
            session,
            project=project,
            name=object_labels.require_name(body.name),
            kind=kind,
            object_uuid=uuid,
            object_name=canonical,
            value=body.value,
            actor=actor_of(token),
        )
        extra = {"label": attached.defined.name} | ({"value": attached.value} if attached.value is not None else {})
        owed = await control.owe(session, announced.model_copy(update={"extra": extra})) if attached.changed else None
    await control.send(owed)
    return await _describe(database, resolver, kind=kind, segments=segments, uuid=uuid)


async def _remove(
    database: Database,
    control: CatalogControl,
    *,
    resolver: Resolver,
    token: Caller | None,
    body: RemoveLabelRequest,
    kind: LabelScope,
    segments: Sequence[str],
    uuid: str,
) -> ObjectLabelsResponse:
    """Remove a label from the object. Only a removal that took one off is announced, in the same transaction."""
    canonical = fga_ids.canonical_object_id(list(segments))
    project = await _project_of(resolver, segments)
    announced = await control.named(
        CatalogControlEvent(
            action=_LABELLED[kind][1], object_type=kind, object_id=_object(kind, uuid), object_name=canonical, actor=actor_of(token), extra={"label": body.name}
        )
    )
    async with database.writing() as session:
        removed = await object_labels.detach(session, project=project, kind=kind, object_uuid=uuid, object_name=canonical, name=body.name)
        owed = await control.owe(session, announced) if removed else None
    await control.send(owed)
    return await _describe(database, resolver, kind=kind, segments=segments, uuid=uuid)


@table_router.post("/{id}/labels/describe", response_model_exclude_none=True)
async def describe_table_labels(*, id: str, table: ResolvedTableDep, database: DatabaseDep, resolver: ResolverDep) -> ObjectLabelsResponse:  # noqa: ARG001
    """The labels the table carries, who set each and when, and the labels of its project it could carry.

    Requires `can_get_metadata`. A label that is only a marker has no value.
    """
    return await _describe(database, resolver, kind="table", segments=table.segments, uuid=table.require_uuid())


@table_router.post("/{id}/labels/set", response_model_exclude_none=True)
async def set_table_label(
    *,
    id: str,  # noqa: ARG001
    body: SetLabelRequest,
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
    resolver: ResolverDep,
) -> ObjectLabelsResponse:
    """Attach a label to the table, or change the value it carries, and answer the table's labels.

    Requires `can_label`, which the table's owner and modifiers hold. Refused with 400 when the table's project does not
    define the label for tables, or the definition does not allow the value. Setting the value the label already has
    changes nothing and is not announced.
    """
    return await _set(
        database,
        control,
        resolver=resolver,
        token=token,
        body=body,
        kind="table",
        segments=table.segments,
        uuid=table.require_uuid(),
    )


@table_router.post("/{id}/labels/remove", response_model_exclude_none=True)
async def remove_table_label(
    *,
    id: str,  # noqa: ARG001
    body: RemoveLabelRequest,
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
    resolver: ResolverDep,
) -> ObjectLabelsResponse:
    """Remove a label from the table, and answer the labels it still carries.

    Requires `can_label`. A label the table does not carry is answered the same way.
    """
    return await _remove(database, control, resolver=resolver, token=token, body=body, kind="table", segments=table.segments, uuid=table.require_uuid())


async def _namespace(id: str, resolver: Resolver, ns: LanceNamespace) -> objects.GovernedObject:
    segments = parse_identifier(id)
    if len(segments) < 2:
        raise InvalidInputError("labels attach to a namespace inside a warehouse, not to the root or a warehouse")
    return await objects.identify_namespace(resolver, ns, segments)


@namespace_router.post("/{id}/labels/describe", response_model_exclude_none=True)
async def describe_namespace_labels(*, id: str, ns: NamespaceDep, database: DatabaseDep, resolver: ResolverDep) -> ObjectLabelsResponse:
    """The labels the namespace carries, who set each and when, and the labels of its project it could carry.

    Requires `can_get_metadata`. The root and a warehouse carry no labels: the root is refused with 403, a warehouse
    with 400.
    """
    namespace = await _namespace(id, resolver, ns)
    return await _describe(database, resolver, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


@namespace_router.post("/{id}/labels/set", response_model_exclude_none=True)
async def set_namespace_label(
    *, id: str, body: SetLabelRequest, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> ObjectLabelsResponse:
    """Attach a label to the namespace, or change the value it carries, and answer the namespace's labels.

    Requires `can_label`. Refused with 400 when the namespace's project does not define the label for namespaces, or the
    definition does not allow the value. Setting the value the label already has changes nothing and is not announced.
    """
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.hold_a_namespace_row(ns, namespace, database=database)
    return await _set(database, control, resolver=resolver, token=token, body=body, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


@namespace_router.post("/{id}/labels/remove", response_model_exclude_none=True)
async def remove_namespace_label(
    *, id: str, body: RemoveLabelRequest, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> ObjectLabelsResponse:
    """Remove a label from the namespace, and answer the labels it still carries.

    Requires `can_label`. A label the namespace does not carry is answered the same way.
    """
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.require_namespace_as_identified(ns, namespace)
    return await _remove(database, control, resolver=resolver, token=token, body=body, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


def _project(id: str) -> str:
    if not CONTROL_ID_RE.match(id):
        raise InvalidInputError(f"invalid project id {id!r}: must match {CONTROL_ID_RE.pattern}")
    return id


async def _registered(database: Database, project: str) -> str:
    """The project's id, if the project exists.

    Raises:
        ProjectNotFoundError: It does not.
    """
    async with database.reading() as session:
        registered = await project_registry.get_project(session, project)
    if registered is None:
        raise ProjectNotFoundError(f"project not found: {project}")
    return project


async def _project_opened_by(id: str, context: AuthzContextDep, database: DatabaseDep, *, relation: Literal["member", "can_get_metadata"]) -> str:
    """The project's id, for whoever holds `relation` on it and for an estate admin.

    Anyone else is answered 404 as for a missing project, so the answer does not say that the project exists.
    """
    project = _project(id)
    obj = fga_ids.project_object(project)
    doors = [decisions.Right(relation="can_list_all_projects", obj=context.settings.fga_root_object), decisions.Right(relation=relation, obj=obj)]
    try:
        await door_gates.require_any_relation(context, doors=doors, about=obj)
    except PermissionDeniedError as exc:
        raise ProjectNotFoundError(f"project not found: {project}") from exc
    return await _registered(database, project)


async def _administered_project(id: str, context: AuthzContextDep, database: DatabaseDep) -> str:
    """The project's id, for the project's admin."""
    project = _project(id)
    await door_gates.require_relation(context, relation="can_administer", obj=fga_ids.project_object(project))
    return await _registered(database, project)


@projects_router.get("/{id}/labels", response_model_exclude_none=True)
async def list_label_definitions(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> list[LabelDefinition]:
    """Every label the project defines, in the order of their names.

    Open to a member of the project and to whoever may list every project; anyone else is answered 404.
    """
    project = await _project_opened_by(id, context, database, relation="member")
    async with database.reading() as session:
        return await object_labels.definitions(session, project)


@projects_router.post("/{id}/labels/define", response_model_exclude_none=True)
async def define_label(
    *, id: str, body: LabelDefinitionRequest, context: AuthzContextDep, database: DatabaseDep, control: ControlEmitterDep
) -> LabelDefinition:
    """Define a label in the project, extend the definition of that name, or rename one.

    Requires `can_administer` on the project. Labels already attached must stay valid, so a change of the label's kind, or
    a smaller scope or set of allowed values, is refused with 400. Sending the definition again as it stands changes
    nothing.

    `renamed_from` names the label to rename to `name`, and the rest of the body is its definition from then on, under the
    same rules. The objects that carry the label keep it. Refused with 404 when the project defines no label of that name,
    and with 409 (code 2) when it defines another one named `name`.
    """
    project = await _administered_project(id, context, database)
    asked = object_labels.proposed(
        project=project,
        name=body.name,
        description=body.description,
        scope=body.scope,
        kind=body.kind,
        allowed_values=body.allowed_values,
        actor=actor_of(context.token),
    )
    current = object_labels.require_name(body.renamed_from) if body.renamed_from is not None else None
    async with database.writing() as session:
        await project_registry.require_held(session, project)
        defined, changed = await (object_labels.define(session, asked) if current is None else object_labels.rename(session, asked, current=current))
        owed = (
            await owe_control(
                control,
                session,
                action="label_defined",
                object_type="label",
                object_id=object_labels.label_object(defined.uuid),
                actor=actor_of(context.token),
                extra={"project": project, "name": defined.name} | ({"renamed_from": current} if current not in (None, defined.name) else {}),
            )
            if changed
            else None
        )
    await control.send(owed)
    return defined


@projects_router.post("/{id}/labels/{name}/delete", response_model_exclude_none=True)
async def delete_label_definition(*, id: str, name: str, context: AuthzContextDep, database: DatabaseDep, control: ControlEmitterDep) -> LabelDefinition:
    """Delete a label definition of the project.

    Requires `can_administer` on the project. Refused with 409 while a table or namespace of the project carries the
    label; the refusal says how many and names up to five. An object in the trash does not count, and has lost the
    label if it is restored later.
    """
    project = await _administered_project(id, context, database)
    async with database.writing() as session:
        deleted = await object_labels.delete_definition(session, project, name=object_labels.require_name(name))
        owed = await owe_control(
            control,
            session,
            action="label_deleted",
            object_type="label",
            object_id=object_labels.label_object(deleted.uuid),
            actor=actor_of(context.token),
            extra={"project": project, "name": deleted.name},
        )
    await control.send(owed)
    return deleted


@projects_router.get("/{id}/labels/objects", response_model_exclude_none=True)
async def list_labelled_objects(
    *,
    id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    label: Annotated[str | None, Query(description="Only the objects carrying this label.")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    page_token: Annotated[str | None, Query(description="Continue after this object (the previous page's `page_token`).")] = None,
) -> LabelledObjectsResponse:
    """The project's labelled tables and namespaces with their labels, a page at a time.

    Open to whoever may see something in the project (`can_get_metadata`) and to whoever may list every project; anyone else
    is answered 404. An object is listed when the caller holds `can_get_metadata` on it, under its current name. One in the
    trash is not listed. A label the project does not define answers an empty list. A page may be short, or empty, while
    more objects follow: read on while the answer has a `page_token`.
    """
    project = await _project_opened_by(id, context, database, relation="can_get_metadata")

    async def fetch(after: str | None, size: int) -> list[tuple[str, ObjectLabelsResponse]]:
        async with database.reading() as session:
            found = await object_labels.labelled(session, project, label=label, after=after, size=size)
        return [(item.key, item.labels) for item in found]

    async def judged_on(batch: Sequence[ObjectLabelsResponse]) -> list[str | None]:
        return [_object(item.kind, item.uuid) for item in batch]

    page, next_token = await visible_pages.judged_rows(
        decisions.authorization(context),
        relation="can_get_metadata",
        fetch=fetch,
        objects_of=judged_on,
        after=page_token or None,
        limit=limit,
    )
    return LabelledObjectsResponse(project=project, objects=list(page), page_token=next_token)
