"""Label doors: the labels a project defines, and their attachment to its tables and namespaces (ADR 0211).

Every door is rask's own, so it mounts at ``/management/v1`` and inherits the three rungs `api/v1/router.py` gives
every route.

- **On a table or namespace**, addressed by name as every governed door is and keyed by the object's uuid:
  ``…/labels/describe`` is a metadata read, and the router asks ``can_get_metadata``; ``…/labels/set`` and
  ``…/labels/remove`` change how the object is classified, and the router asks ``can_label``, the owner's act, as
  arming protection is (`catalog.api.authz`). Each change is announced as an untargeted control event, owed in the
  change's own transaction (ADR 0230 §7), as a definition's is.
- **On a project**, which the router does not guard, so each door gates itself as the project's other doors do: the
  definitions and the labelled objects are read by a member of the project or the estate admin, and anyone else is
  answered the missing project's 404; a definition is made, evolved and deleted by the project's admin
  (``can_administer``).

A label authorizes nothing: no door reads one to decide whether to answer.
"""

import logging
from collections.abc import Sequence
from typing import Annotated, Final
from uuid import uuid7

from fastapi import APIRouter, Query
from lance_namespace import InvalidInputError, LanceNamespace, NamespaceNotFoundError, PermissionDeniedError, TableNotFoundError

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
from catalog.services import events_owed, object_labels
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
    """The OpenFGA object the labelled ``kind`` is held by (ADR 0173 §8)."""
    return fga_ids.table_object(uuid) if kind == "table" else fga_ids.namespace_object(uuid)


#: The control actions an attachment and a removal announce, by the kind of object labelled.
_LABELLED: Final[frozendict[LabelScope, tuple[ControlAction, ControlAction]]] = frozendict(
    {
        "table": ("table_labelled", "table_unlabelled"),
        "namespace": ("namespace_labelled", "namespace_unlabelled"),
    }
)


async def _project_of(resolver: Resolver, segments: Sequence[str]) -> str:
    """The project the object ``segments`` names lies in: its warehouse's.

    Raises:
        InvalidInputError: The object lies in the estate's own warehouse, which no project owns, so no project's labels
            can reach it.
    """
    project = await resolver.project_of(segments[0])
    if project is None:
        raise InvalidInputError(f"{fga_ids.canonical_object_id(list(segments))} lies in no project's warehouse, so no project's labels apply to it")
    return project


async def _describe(database: Database, resolver: Resolver, *, kind: LabelScope, segments: Sequence[str], uuid: str) -> ObjectLabelsResponse:
    """The object's labels, and the labels its project defines for its kind, which its owner may attach."""
    project = await _project_of(resolver, segments)
    async with database.reading() as session:
        carried = await object_labels.labels_of(session, uuid)
        defined = await object_labels.definitions(session, project)
    return ObjectLabelsResponse(
        kind=kind,
        id=fga_ids.canonical_object_id(list(segments)),
        uuid=uuid,
        labels=carried,
        available=[d for d in defined if kind in d.scope],
    )


async def _uuid_now(ns: LanceNamespace, resolver: Resolver, kind: LabelScope, *, segments: Sequence[str]) -> str | None:
    """The uuid of the object the name holds now, ``None`` when it holds none."""
    try:
        return (await objects.standing(ns, await resolver.database(), kind, segments=list(segments))).uuid
    except TableNotFoundError, NamespaceNotFoundError:
        return None


async def _set(
    ns: LanceNamespace,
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
    """Attach ``body``'s label to the object, judged against the definition its project holds, and announce it in the
    attach's transaction, so the label and its announcement commit together or not at all.

    The object's end deletes its labels with its row. A table's row is held for the write, and a rename or a drop to the
    trash keeps it, so a table's label is never one nothing ends. A namespace's attach may write its row after its end
    deleted it, so the name is resolved again after the write, and where it no longer holds this namespace the label is
    taken back with its announcement, which no one has published yet: the door publishes it only after that read, and the
    relay only past its grace. Where the relay published it all the same, the take-back is announced too. Only the label
    this attach wrote, at the row's revision it wrote it at, is taken back: a namespace a drop put in the trash keeps it
    for its undrop, and one an undrop restored since carries it, answered as an attach that landed once its name holds it.
    """
    project = await _project_of(resolver, segments)
    canonical = fga_ids.canonical_object_id(list(segments))
    labelled, unlabelled = _LABELLED[kind]
    # Named before the transaction opens, since naming reads the store; the value the definition judges is set inside it.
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
        defined, value = attached.defined, attached.value
        owed = await control.owe(session, announced.model_copy(update={"extra": {"label": defined.name, **({"value": value} if value is not None else {})}}))
    if kind == "namespace" and await _uuid_now(ns, resolver, kind, segments=segments) != uuid:
        taken_back = announced.model_copy(update={"action": unlabelled, "event_id": uuid7().hex, "extra": {"label": defined.name}})
        async with database.writing() as session:
            taken = await object_labels.take_back(session, object_uuid=uuid, definition_uuid=defined.uuid, revision=attached.revision)
            published = taken and owed is not None and not await events_owed.withdraw(session, owed.event_id)
            undone = await control.owe(session, taken_back) if published else None
        await control.send(undone)
        if not taken:
            # The row moved on since the attach (a drop to the trash, or an undrop after it), and the label stays on it.
            await control.send(owed)
            if await _uuid_now(ns, resolver, kind, segments=segments) == uuid:
                return await _describe(database, resolver, kind=kind, segments=segments, uuid=uuid)
        raise NamespaceNotFoundError(f"namespace not found: {canonical}")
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
    """Remove ``body``'s label from the object (idempotent), announcing a removal that took a label off in its own
    transaction."""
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
async def describe_table_labels(*, id: str, table: ResolvedTableDep, database: DatabaseDep, resolver: ResolverDep) -> ObjectLabelsResponse:
    """The labels the table carries, each with its value (``None`` for a marker). Read at ``can_get_metadata``."""
    return await _describe(database, resolver, kind="table", segments=table.segments, uuid=table.require_uuid())


@table_router.post("/{id}/labels/set", response_model_exclude_none=True)
async def set_table_label(
    *,
    id: str,
    body: SetLabelRequest,
    ns: NamespaceDep,
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
    resolver: ResolverDep,
) -> ObjectLabelsResponse:
    """Attach a label the table's project defines, or change the value it carries; the table's labels after. Asked at
    ``can_label``, the table owner's."""
    return await _set(
        ns,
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
    *, id: str, body: RemoveLabelRequest, table: ResolvedTableDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> ObjectLabelsResponse:
    """Remove a label from the table (idempotent); the table's labels after. Asked at ``can_label``."""
    return await _remove(database, control, resolver=resolver, token=token, body=body, kind="table", segments=table.segments, uuid=table.require_uuid())


async def _namespace(id: str, resolver: Resolver, ns: LanceNamespace) -> objects.GovernedObject:
    segments = parse_identifier(id)
    if len(segments) < 2:
        raise InvalidInputError("labels attach to a namespace inside a warehouse, not to the root or a warehouse")
    return await objects.identify_namespace(resolver, ns, segments)


@namespace_router.post("/{id}/labels/describe", response_model_exclude_none=True)
async def describe_namespace_labels(*, id: str, ns: NamespaceDep, database: DatabaseDep, resolver: ResolverDep) -> ObjectLabelsResponse:
    """The labels the namespace carries. Read at ``can_get_metadata``."""
    namespace = await _namespace(id, resolver, ns)
    return await _describe(database, resolver, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


@namespace_router.post("/{id}/labels/set", response_model_exclude_none=True)
async def set_namespace_label(
    *, id: str, body: SetLabelRequest, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> ObjectLabelsResponse:
    """Attach a label the namespace's project defines; the namespace's labels after. Asked at ``can_label``."""
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.require_namespace_as_identified(ns, namespace)
    return await _set(ns, database, control, resolver=resolver, token=token, body=body, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


@namespace_router.post("/{id}/labels/remove", response_model_exclude_none=True)
async def remove_namespace_label(
    *, id: str, body: RemoveLabelRequest, ns: NamespaceDep, database: DatabaseDep, token: CurrentToken, control: ControlEmitterDep, resolver: ResolverDep
) -> ObjectLabelsResponse:
    """Remove a label from the namespace (idempotent). Asked at ``can_label``."""
    namespace = await _namespace(id, resolver, ns)
    await hierarchy.require_namespace_as_identified(ns, namespace)
    return await _remove(database, control, resolver=resolver, token=token, body=body, kind="namespace", segments=namespace.segments, uuid=namespace.uuid)


def _project(id: str) -> str:
    if not CONTROL_ID_RE.match(id):
        raise InvalidInputError(f"invalid project id {id!r}: must match {CONTROL_ID_RE.pattern}")
    return id


async def _registered(database: Database, project: str) -> str:
    """``project``, once its gate passed, if the registry holds it.

    Raises:
        ProjectNotFoundError: It does not.
    """
    async with database.reading() as session:
        registered = await project_registry.get_project(session, project)
    if registered is None:
        raise ProjectNotFoundError(f"project not found: {project}")
    return project


async def _readable_project(id: str, context: AuthzContextDep, database: DatabaseDep) -> str:
    """``id``, for a caller its project list shows the project to: a member, or the estate admin. Anyone else, and a
    project the registry does not hold, is answered the missing project's 404 ([[LH-587]])."""
    project = _project(id)
    doors = [("can_list_all_projects", context.settings.fga_root_object), ("member", fga_ids.project_object(project))]
    try:
        await door_gates.require_any_relation(context, doors=doors)
    except PermissionDeniedError as exc:
        raise ProjectNotFoundError(f"project not found: {project}") from exc
    return await _registered(database, project)


async def _administered_project(id: str, context: AuthzContextDep, database: DatabaseDep) -> str:
    """``id``, for its project's admin; a project the registry does not hold is not found, after the gate."""
    project = _project(id)
    await door_gates.require_relation(context, relation="can_administer", obj=fga_ids.project_object(project))
    return await _registered(database, project)


@projects_router.get("/{id}/labels", response_model_exclude_none=True)
async def list_label_definitions(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> list[LabelDefinition]:
    """Every label the project defines, by name, for a member of it or the estate admin."""
    project = await _readable_project(id, context, database)
    async with database.reading() as session:
        return await object_labels.definitions(session, project)


@projects_router.post("/{id}/labels/define", response_model_exclude_none=True)
async def define_label(
    *, id: str, body: LabelDefinitionRequest, context: AuthzContextDep, database: DatabaseDep, control: ControlEmitterDep
) -> LabelDefinition:
    """Define a label, or evolve the definition its name holds: its scope and allowed values only grow and its kind
    never changes, so every label already attached stays valid. A definition applied again as it stands announces
    nothing. The project's admin's act."""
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
    async with database.writing() as session:
        defined, changed = await object_labels.define(session, asked)
        owed = (
            await owe_control(
                control,
                session,
                action="label_defined",
                object_type="label",
                object_id=object_labels.label_object(defined.uuid),
                actor=actor_of(context.token),
                extra={"project": project, "name": defined.name},
            )
            if changed
            else None
        )
    await control.send(owed)
    return defined


@projects_router.post("/{id}/labels/{name}/delete", response_model_exclude_none=True)
async def delete_label_definition(
    *, id: str, name: str, context: AuthzContextDep, database: DatabaseDep, control: ControlEmitterDep, resolver: ResolverDep
) -> LabelDefinition:
    """Delete a label the project defines, once no standing object of the project carries it (409 otherwise, naming
    each as it is named now), with every label attached under it: an object in the trash does not hold the definition,
    and restored after the delete, it shows no such label. The project's admin's act.

    A carrying namespace its name no longer holds ended while its label was being attached, and nobody can address it to
    remove the label, so it is not counted: each carrying namespace's name is read before the delete."""
    project = await _administered_project(id, context, database)
    label = object_labels.require_name(name)
    async with database.reading() as session:
        carrying = await object_labels.carrying_namespaces(session, project, name=label)
    ended = [carrier for carrier in carrying if await resolver.namespace_uuid(parse_identifier(carrier.name)) != carrier.uuid]
    async with database.writing() as session:
        deleted = await object_labels.delete_definition(session, project, name=label, ended=ended)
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
    """The project's labelled tables and namespaces the caller may see (``can_get_metadata`` on each, judged on its
    uuid), each named as it is named now, with its labels. An object that is gone or in the trash is listed to nobody.
    Paged in the order of the objects' kinds and uuids, a keyset read of the project's own labels."""
    project = await _readable_project(id, context, database)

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
