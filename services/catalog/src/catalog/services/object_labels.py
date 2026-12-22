"""The labels a project defines, and those its tables and namespaces carry.

A label classifies an object for people, such as `pii` or `domain=finance`. It grants nothing and refuses no write
(ADR 0211). An object keeps its labels through a rename and in the trash, and they end with its row.

A label is attached only while the object has a row. A namespace may have none, so give it one first
(`catalog.api.authz.hierarchy.hold_a_namespace_row`).

Every function runs in its caller's transaction.
"""

import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from typing import Final

import psycopg
from lance_namespace import ConcurrentModificationError, InvalidInputError, NamespaceAlreadyExistsError, NamespaceNotEmptyError, TableNotFoundError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, and_, func, tuple_
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.display_text import why_not_displayable
from catalog.core.not_found import LabelNotFoundError
from catalog.core.rows import LabelDefinitionRow, LabelRow
from catalog.schemas import LabelAttachment, LabelDefinition, LabelKind, LabelScope, ObjectLabelsResponse
from catalog.services import namespace_judgements
from lakehouse.naming import PLATFORM_PREFIX
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = [
    "NAME_RE",
    "VALUE_MAX",
    "Attached",
    "Carried",
    "LabelledObject",
    "define",
    "definitions",
    "delete_definition",
    "detach",
    "judged_value",
    "label_object",
    "labelled",
    "labels_of",
    "proposed",
    "rename",
    "require_displayable",
    "require_name",
    "set_label",
]

#: A label's name: up to four parts joined by `.`, such as `pii.contact`. Lower case only, so that a name has one spelling.
#: It ends in `\Z` because `$` also matches before a final newline, and `rask\n` would not read as the reserved name.
NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}(\.[a-z0-9][a-z0-9_-]{0,62}){0,3}\Z")
#: The most characters of a label's value.
VALUE_MAX: Final = 256
#: The most objects that the error of a refused delete names.
_CARRIERS_NAMED: Final = 5


class LabelledObject(BaseModel):
    """One object of a listing, with its labels."""

    model_config = ConfigDict(frozen=True)

    #: The object as `<kind>:<uuid>`, which `labelled` takes as `after`.
    key: str
    labels: ObjectLabelsResponse


class Attached(BaseModel):
    """The label an object carries after an attach."""

    model_config = ConfigDict(frozen=True)

    defined: LabelDefinition
    value: str | None
    #: False where the object already carried the label with this value.
    changed: bool


def label_object(definition_uuid: str) -> str:
    """The name of a label's definition in control events."""
    return f"label:{definition_uuid}"


def require_name(name: str) -> str:
    """Answer `name` if it can name a label.

    Raises:
        InvalidInputError: It does not match `NAME_RE`, or it is `rask` or a name under it, which the platform keeps.
    """
    if not NAME_RE.match(name):
        raise InvalidInputError(f"label name {name!r} must match {NAME_RE.pattern}")
    if f"{name}.".startswith(PLATFORM_PREFIX):
        raise InvalidInputError(f"label name {name!r} is the platform's: names under rask are reserved")
    return name


def require_displayable(text: str, *, what: str) -> str:
    """Answer `text` if it can be shown to a reader as it is written. `what` names it in the error.

    Raises:
        InvalidInputError: It holds a control, bidirectional control or invisible character, or is not in Unicode NFC.
    """
    if (why := why_not_displayable(text)) is not None:
        raise InvalidInputError(f"{what} is refused: {why}")
    return text


def proposed(
    *,
    project: str,
    name: str,
    description: str | None,
    scope: list[LabelScope],
    kind: LabelKind,
    allowed_values: list[str] | None,
    actor: str | None,
) -> LabelDefinitionRow:
    """Check the definition a caller asks for, without reading the one that stands. Pass the result to `define`.

    Raises:
        InvalidInputError: The name, scope, description or allowed values are not valid. Only an `enumerated` label has
            allowed values, and it needs at least one.
    """
    require_name(name)
    if description is not None:
        require_displayable(description, what="a label's description")
    if not scope or len(set(scope)) != len(scope):
        raise InvalidInputError("a label's scope names each object kind it applies to once, and at least one")
    if kind == "enumerated":
        if not allowed_values or len(set(allowed_values)) != len(allowed_values):
            raise InvalidInputError("an enumerated label names each of its allowed values once, and at least one")
        if any(not value or len(value) > VALUE_MAX for value in allowed_values):
            raise InvalidInputError(f"an allowed value holds 1 to {VALUE_MAX} characters")
        for value in allowed_values:
            require_displayable(value, what="an allowed value")
    elif allowed_values is not None:
        raise InvalidInputError(f"a {kind} label names no allowed values")
    return LabelDefinitionRow(
        id=uuid.uuid4(),
        project=project,
        name=name,
        description=description,
        scope=sorted(scope),
        kind=kind,
        allowed_values=allowed_values,
        defined_by=actor,
    )


def _shown(row: LabelDefinitionRow) -> LabelDefinition:
    return LabelDefinition.model_validate(
        {
            "uuid": str(row.id),
            "project": row.project,
            "name": row.name,
            "description": row.description,
            "scope": row.scope,
            "kind": row.kind,
            "allowed_values": row.allowed_values,
            "defined_by": row.defined_by,
            "defined_at": row.defined_at,
        }
    )


def _evolution(stored: LabelDefinitionRow, asked: LabelDefinitionRow) -> dict[str, object]:
    """The columns that `asked` changes; refuses a change that could make a label already attached invalid."""
    if asked.kind != stored.kind:
        raise InvalidInputError(f"label {stored.name!r} is {stored.kind}: a label's kind never changes; define another name")
    if dropped := sorted(set(stored.scope) - set(asked.scope)):
        raise InvalidInputError(f"label {stored.name!r} applies to {', '.join(dropped)}: a label's scope only grows")
    if dropped_values := sorted(set(stored.allowed_values or []) - set(asked.allowed_values or [])):
        raise InvalidInputError(f"label {stored.name!r} allows {', '.join(dropped_values)}: a label's allowed values only grow")
    asked_columns = {"description": asked.description, "scope": asked.scope, "allowed_values": asked.allowed_values}
    return {name: value for name, value in asked_columns.items() if getattr(stored, name) != value}


async def define(session: AsyncSession, asked: LabelDefinitionRow) -> tuple[LabelDefinition, bool]:
    """Define a label, or change the definition its name already has.

    The kind of a label never changes, and its scope and allowed values only grow, so that attached labels stay valid.

    Returns:
        The definition as it stands now, and whether this call changed anything.

    Raises:
        InvalidInputError: The change is not one of those, or the label was deleted or renamed meanwhile.
    """
    created = await session.exec(
        insert(LabelDefinitionRow).values(**asked.model_dump(exclude={"defined_at"})).on_conflict_do_nothing().returning(LabelDefinitionRow)
    )
    if (row := created.scalars().first()) is not None:
        return _shown(row), True
    stored = await _definition_row(session, asked.project, asked.name, for_update=True)
    if stored is None:
        raise InvalidInputError(f"label {asked.name!r} was deleted or renamed while it was defined; define it again")
    return await _changed(session, stored, _evolution(stored, asked))


async def _changed(session: AsyncSession, stored: LabelDefinitionRow, changes: dict[str, object]) -> tuple[LabelDefinition, bool]:
    if not changes:
        return _shown(stored), False
    changed = await session.exec(update(LabelDefinitionRow).where(col(LabelDefinitionRow.id) == stored.id).values(**changes).returning(LabelDefinitionRow))
    return _shown(changed.scalars().one()), True


async def rename(session: AsyncSession, asked: LabelDefinitionRow, *, current: str) -> tuple[LabelDefinition, bool]:
    """Give the label named `current` the definition `asked`, its name included, under the rules of `define`.

    Objects carry a label by its definition's id, so each keeps it.

    Returns:
        The definition as it stands now, and whether this call changed anything.

    Raises:
        LabelNotFoundError: The project defines no label named `current`.
        NamespaceAlreadyExistsError: The project defines another label of the new name.
        InvalidInputError: The change is not one `define` makes.
    """
    stored = await _definition_row(session, asked.project, current, for_update=True)
    if stored is None:
        raise LabelNotFoundError(f"label not found: {current}")
    changes = _evolution(stored, asked) | ({"name": asked.name} if asked.name != stored.name else {})
    try:
        return await _changed(session, stored, changes)
    except sa_exc.IntegrityError as exc:
        if isinstance(exc.orig, psycopg.errors.UniqueViolation):
            raise NamespaceAlreadyExistsError(f"project {asked.project!r} already defines a label named {asked.name!r}") from exc
        raise


async def _definition_row(session: AsyncSession, project: str, name: str, *, for_update: bool = False) -> LabelDefinitionRow | None:
    read = select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name)
    found = await session.exec(read.with_for_update() if for_update else read)
    return found.first()


async def definitions(session: AsyncSession, project: str) -> list[LabelDefinition]:
    """Every label that `project` defines, ordered by name."""
    found = await session.exec(select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project).order_by(col(LabelDefinitionRow.name)))
    return [_shown(row) for row in found.all()]


def judged_value(defined: LabelDefinition, *, kind: LabelScope, value: str | None) -> str | None:
    """Answer `value` if the label may carry it on an object of `kind`. A `marker` label carries `None`.

    Raises:
        InvalidInputError: The label does not apply to such an object, or it may not carry the value.
    """
    if kind not in defined.scope:
        raise InvalidInputError(f"label {defined.name!r} applies to {', '.join(defined.scope)}, not to a {kind}")
    if defined.kind == "marker":
        if value is not None:
            raise InvalidInputError(f"label {defined.name!r} is a marker: it carries no value")
        return None
    if not value or len(value) > VALUE_MAX:
        raise InvalidInputError(f"label {defined.name!r} carries a value of 1 to {VALUE_MAX} characters")
    require_displayable(value, what=f"label {defined.name!r}'s value")
    if defined.kind == "enumerated" and value not in (defined.allowed_values or []):
        raise InvalidInputError(f"label {defined.name!r} takes one of {', '.join(defined.allowed_values or [])}")
    return value


async def set_label(
    session: AsyncSession,
    *,
    project: str,
    name: str,
    kind: LabelScope,
    object_uuid: str,
    object_name: str,
    value: str | None,
    actor: str | None,
) -> Attached:
    """Attach a label to an object, or replace the value it carries.

    A label the object carries with this value keeps who set it and when. Its `object_name` stays too: only a
    namespace's is ever read (`_named_now`), and a namespace is never renamed.

    The rows of the definition and the object are locked, so neither can be deleted before this transaction ends.

    Raises:
        InvalidInputError: The project defines no such label, or the object may not carry it with this value.
        TableNotFoundError: The table has ended.
        ConcurrentModificationError: The namespace has no row, or a grant repair has claimed it. Nothing was set.
    """
    held = await session.exec(
        select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name).with_for_update(key_share=True)
    )
    if (defined_row := held.first()) is None:
        raise InvalidInputError(f"project {project!r} defines no label {name!r}; its admin defines it first")
    defined = _shown(defined_row)
    judged = judged_value(defined, kind=kind, value=value)
    key = uuid.UUID(object_uuid)
    standing = await session.exec(
        select(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == key, col(GovernedObjectRow.kind) == kind).with_for_update(key_share=True)
    )
    if (row := standing.first()) is None:
        if kind == "table":
            raise TableNotFoundError(f"table not found: {object_name}")
        raise ConcurrentModificationError(f"namespace {object_name} ended while its label was set; nothing was set")
    _require_unjudged(kind, row.owed_step, object_name=object_name)
    values = {
        "object_uuid": key,
        "definition": defined_row.id,
        "project": project,
        "kind": kind,
        "value": judged,
        "object_name": object_name,
        "set_by": actor,
    }
    written = insert(LabelRow).values(**values)
    replaced = {column: written.excluded[column] for column in ("value", "object_name", "set_by")} | {"set_at": func.clock_timestamp()}
    # The database compares the values with the row locked, so of two equal requests at once only one changes the label.
    differs = col(LabelRow.value).is_distinct_from(written.excluded.value)
    changed = await session.exec(
        written.on_conflict_do_update(index_elements=["object_uuid", "definition"], set_=replaced, where=differs).returning(col(LabelRow.definition))
    )
    return Attached(defined=defined, value=judged, changed=changed.first() is not None)


def _require_unjudged(kind: LabelScope, owed: str | None, *, object_name: str) -> None:
    """Refuse to write a label while a grant repair has claimed the namespace's row, since it may delete that row."""
    if kind == "namespace" and owed == namespace_judgements.STEP:
        raise ConcurrentModificationError(f"namespace {object_name} is being judged by the drift repair; retry shortly")


async def detach(session: AsyncSession, *, project: str, kind: LabelScope, object_uuid: str, object_name: str, name: str) -> bool:
    """Remove a label from an object, and answer whether the object carried it.

    Raises:
        ConcurrentModificationError: A grant repair has claimed the namespace. Retry shortly.
    """
    held = select(GovernedObjectRow.owed_step).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid)).with_for_update(key_share=True)
    _require_unjudged(kind, (await session.exec(held)).first(), object_name=object_name)
    defined = select(LabelDefinitionRow.id).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name).scalar_subquery()
    removed = await session.exec(
        delete(LabelRow).where(col(LabelRow.object_uuid) == uuid.UUID(object_uuid), col(LabelRow.definition) == defined).returning(col(LabelRow.definition))
    )
    return removed.first() is not None


class Carried(BaseModel):
    """The labels one object carries, each by its name."""

    model_config = ConfigDict(frozen=True)

    #: The value of each; a `marker` label has `None`.
    values: dict[str, str | None] = Field(default_factory=dict)
    attachments: dict[str, LabelAttachment] = Field(default_factory=dict)

    def answer(self, kind: LabelScope, *, id: str, uuid: str, available: list[LabelDefinition] | None = None) -> ObjectLabelsResponse:
        """The answer that names the object `id`."""
        return ObjectLabelsResponse(kind=kind, id=id, uuid=uuid, labels=self.values, attachments=self.attachments, available=available)


async def labels_of(session: AsyncSession, project: str, object_uuids: Collection[uuid.UUID]) -> dict[uuid.UUID, Carried]:
    """The labels of `project` that each of the objects carries, ordered by name. An object that carries none is left out."""
    found = await session.exec(
        select(LabelRow, LabelDefinitionRow.name)
        .join(LabelDefinitionRow, col(LabelDefinitionRow.id) == col(LabelRow.definition))
        .where(col(LabelRow.project) == project, col(LabelRow.object_uuid).in_(object_uuids))
        .order_by(col(LabelDefinitionRow.name))
    )
    values: defaultdict[uuid.UUID, dict[str, str | None]] = defaultdict(dict)
    attachments: defaultdict[uuid.UUID, dict[str, LabelAttachment]] = defaultdict(dict)
    for label, name in found.all():
        values[label.object_uuid][name] = label.value
        attachments[label.object_uuid][name] = LabelAttachment.model_validate(label, from_attributes=True)
    return {object_uuid: Carried(values=named, attachments=attachments[object_uuid]) for object_uuid, named in values.items()}


def _scope(kind: str) -> LabelScope:
    """Narrow a kind read as text; raises `TypeError` for one that no label applies to."""
    match kind:
        case "table" | "namespace":
            return kind
        case _:
            raise TypeError(f"a label row names the kind {kind!r}, which no label applies to")


def _named_now() -> ColumnElement[str]:
    """A labelled object's name. A namespace's row holds none, so its name is the one recorded with the label."""
    return func.coalesce(col(GovernedObjectRow.name), col(LabelRow.object_name))


async def _carriers(session: AsyncSession, defined: LabelDefinition) -> list[str]:
    """The names of the objects that carry the label, without those in the trash, whose labels nobody can remove."""
    found = await session.exec(
        select(_named_now())
        .select_from(LabelRow)
        .join(GovernedObjectRow, col(GovernedObjectRow.object_uuid) == col(LabelRow.object_uuid))
        .where(col(LabelRow.definition) == uuid.UUID(defined.uuid), col(GovernedObjectRow.dropped_at).is_(None))
        .order_by(_named_now())
    )
    return [str(name) for name in found.all()]


async def delete_definition(session: AsyncSession, project: str, *, name: str) -> LabelDefinition:
    """Delete a label's definition, and answer it. Objects in the trash lose the label.

    Raises:
        LabelNotFoundError: The project defines no such label.
        NamespaceNotEmptyError: An object outside the trash carries the label.
    """
    row = await _definition_row(session, project, name, for_update=True)
    if row is None:
        raise LabelNotFoundError(f"label not found: {name}")
    deleted = _shown(row)
    if carried := await _carriers(session, deleted):
        named = ", ".join(carried[:_CARRIERS_NAMED])
        raise NamespaceNotEmptyError(f"label {name!r} is attached to {len(carried)} object(s) ({named}); remove it from each first")
    await session.exec(delete(LabelDefinitionRow).where(col(LabelDefinitionRow.id) == row.id))
    return deleted


def _listing_key(token: str) -> tuple[LabelScope, uuid.UUID]:
    """Read a `LabelledObject.key`; raises `InvalidInputError` for a text that is not one."""
    kind, _, object_uuid = token.partition(":")
    try:
        return _scope(kind), uuid.UUID(object_uuid)
    except (TypeError, ValueError) as exc:
        raise InvalidInputError(f"page token {token!r} names no labelled object") from exc


async def labelled(session: AsyncSession, project: str, *, label: str | None, after: str | None, size: int) -> Sequence[LabelledObject]:
    """At most `size` labelled objects of a project past the key `after`, ordered by kind and uuid, without the trash.

    With `label`, only the objects that carry it. Each object comes with all its labels.

    Raises:
        InvalidInputError: `after` is not a `LabelledObject.key`.
    """
    standing = and_(col(GovernedObjectRow.object_uuid) == col(LabelRow.object_uuid), col(GovernedObjectRow.dropped_at).is_(None))
    objects = (
        select(LabelRow.kind, LabelRow.object_uuid, func.max(_named_now()))
        .join(GovernedObjectRow, standing)
        .where(col(LabelRow.project) == project)
        .group_by(col(LabelRow.kind), col(LabelRow.object_uuid))
        .order_by(col(LabelRow.kind), col(LabelRow.object_uuid))
        .limit(size)
    )
    if after is not None:
        kind, after_uuid = _listing_key(after)
        objects = objects.where(tuple_(col(LabelRow.kind), col(LabelRow.object_uuid)) > tuple_(kind, after_uuid))
    if label is not None:
        carrying = (
            select(LabelRow.object_uuid)
            .join(LabelDefinitionRow, col(LabelDefinitionRow.id) == col(LabelRow.definition))
            .where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == label)
        )
        objects = objects.where(col(LabelRow.object_uuid).in_(carrying))
    page = (await session.exec(objects)).all()
    if not page:
        return list[LabelledObject]()
    carried = await labels_of(session, project, [object_uuid for _, object_uuid, _ in page])
    return [
        LabelledObject(key=f"{kind}:{object_uuid}", labels=carried.get(object_uuid, Carried()).answer(_scope(kind), id=str(name), uuid=str(object_uuid)))
        for kind, object_uuid, name in page
    ]
