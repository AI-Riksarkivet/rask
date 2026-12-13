"""Labels a project defines and attaches to its tables and namespaces, rows of the catalog's database (ADR 0211, ADR 0230).

A label classifies an object for the people who find and govern it (`pii`, `domain=finance`, `deprecated`). It grants
nothing, refuses no write and changes no decision any door takes: lance-namespace keeps a namespace's and a table's
free-form properties, and a label is the project's controlled vocabulary over them, held beside the object.

Two tables:

- ``rask.label_definitions``: one row per label name of a project, holding the object kinds it applies to (``scope``),
  how a value is constrained (``kind``: a ``marker`` carries none, ``free_text`` any string, ``enumerated`` one of
  ``allowed_values``) and who defined it. A child of its project's row, so the project's end deletes it. A definition
  evolves only in ways that keep every attached label valid: its scope and its allowed values only grow, and its kind
  never changes.
- ``rask.labels``: one row per label an object carries, with its value, a child of the object's row in
  ``rask.governed_objects`` (keyed by the uuid the catalog minted, so a rename keeps its labels) and of its definition's
  row. The object's end deletes its labels in the transaction that deletes its row, and a definition's delete deletes the
  labels attached under it, so a name defined again starts with none.

A table's row stands from its create, so a label is attached only while that row stands, read under a key-share lock
for the attaching transaction; a rename or a drop to the trash keeps the row, and its labels with it. A namespace may hold
no row until something is kept for it, so the attach writes a bare one, and a namespace that ended while its label was
being attached would leave that row behind its end. Its door takes the label back when the name no longer holds the
namespace after the write (:func:`take_back`), and a definition's delete takes back the label of every carrying
namespace its name no longer holds, the trace of an attach that stopped before it could (:func:`delete_definition`).
Either takes back only what was written at the row's revision it read, so a namespace dropped and undropped meanwhile
keeps its label. While the drift repair judges a namespace, its label doors answer 409 (:func:`_require_unjudged`).

Every function runs in the session its caller's one transaction holds.
"""

import re
import uuid
from collections.abc import Sequence
from typing import Final

from lance_namespace import ConcurrentModificationError, InvalidInputError, NamespaceNotEmptyError, NamespaceNotFoundError, TableNotFoundError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, and_, exists, func, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.display_text import why_not_displayable
from catalog.core.not_found import LabelNotFoundError
from catalog.core.rows import LabelDefinitionRow, LabelRow
from catalog.schemas import LabelDefinition, LabelKind, LabelScope, ObjectLabelsResponse
from catalog.services import namespace_judgements
from lakehouse.naming import PLATFORM_PREFIX
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = [
    "NAME_RE",
    "VALUE_MAX",
    "Attached",
    "Carrier",
    "LabelledObject",
    "carrying_namespaces",
    "define",
    "definitions",
    "delete_definition",
    "detach",
    "judged_value",
    "label_object",
    "labelled",
    "labels_of",
    "proposed",
    "require_displayable",
    "require_name",
    "set_label",
    "take_back",
]

#: A label's name: lower case, so two spellings of one name cannot both be defined; a `.` may group names
#: (`pii.contact`). `rask` and names under it are the platform's.
NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}(\.[a-z0-9][a-z0-9_-]{0,62}){0,3}$")
#: The longest value a free-text or enumerated label holds.
VALUE_MAX: Final = 256
#: The most carriers a definition's refused delete names.
_CARRIERS_NAMED: Final = 5


class LabelledObject(BaseModel):
    """One labelled object a listing found: its key (``<kind>:<uuid>``) and the labels it carries."""

    model_config = ConfigDict(frozen=True)

    key: str
    labels: ObjectLabelsResponse


class Attached(BaseModel):
    """What an attach wrote: the definition it was judged against, the value the object carries, and the revision of the
    object's row it was written at, which a take-back of it names."""

    model_config = ConfigDict(frozen=True)

    defined: LabelDefinition
    value: str | None
    revision: int


class Carrier(BaseModel):
    """A standing namespace carrying a label: its uuid, the name its label recorded, and its row's revision when read."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    name: str
    revision: int


def label_object(definition_uuid: str) -> str:
    """The object a definition's control events name."""
    return f"label:{definition_uuid}"


def require_name(name: str) -> str:
    """``name`` if it can name a label.

    Raises:
        InvalidInputError: It cannot.
    """
    if not NAME_RE.match(name):
        raise InvalidInputError(f"label name {name!r} must match {NAME_RE.pattern}")
    if f"{name}.".startswith(PLATFORM_PREFIX):
        raise InvalidInputError(f"label name {name!r} is the platform's: names under rask are reserved")
    return name


def require_displayable(text: str, *, what: str) -> str:
    """``text``, ``what`` a label holds, if every reader can be shown it as written (`catalog.core.display_text`).

    Raises:
        InvalidInputError: It holds a control or bidirectional control character, or is not in Unicode NFC.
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
    """The definition a caller asks for, judged on its own (its name, its scope, its values against its kind).

    Raises:
        InvalidInputError: The name cannot name a label, the scope is empty or repeats a kind, the values do not
            suit the kind (an ``enumerated`` label names one value at least, each at most ``VALUE_MAX`` characters,
            and no other kind names any), or the description or a value cannot be shown as written
            (:func:`require_displayable`).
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
    """The columns ``asked`` changes on ``stored``, in the ways that keep every label already attached valid.

    Raises:
        InvalidInputError: ``asked`` changes the kind, drops a kind from the scope, or drops an allowed value.
    """
    if asked.kind != stored.kind:
        raise InvalidInputError(f"label {stored.name!r} is {stored.kind}: a label's kind never changes; define another name")
    if dropped := sorted(set(stored.scope) - set(asked.scope)):
        raise InvalidInputError(f"label {stored.name!r} applies to {', '.join(dropped)}: a label's scope only grows")
    if dropped_values := sorted(set(stored.allowed_values or []) - set(asked.allowed_values or [])):
        raise InvalidInputError(f"label {stored.name!r} allows {', '.join(dropped_values)}: a label's allowed values only grow")
    asked_columns = {"description": asked.description, "scope": asked.scope, "allowed_values": asked.allowed_values}
    return {name: value for name, value in asked_columns.items() if getattr(stored, name) != value}


async def define(session: AsyncSession, asked: LabelDefinitionRow) -> tuple[LabelDefinition, bool]:
    """Define ``asked``, or evolve the definition its name holds; the definition that stands and whether this changed it.

    A definition applied again as it stands changes nothing, so a producer that declares its labels on every reconcile
    announces only what moved. Two defines of one name at once are ordered by the name's unique key: the second evolves
    what the first wrote.

    Raises:
        InvalidInputError: The evolution would leave an attached label invalid.
    """
    created = await session.exec(
        insert(LabelDefinitionRow).values(**asked.model_dump(exclude={"defined_at"})).on_conflict_do_nothing().returning(LabelDefinitionRow)
    )
    if (row := created.scalars().first()) is not None:
        return _shown(row), True
    stored = await _definition_row(session, asked.project, asked.name, for_update=True)
    if stored is None:
        raise InvalidInputError(f"label {asked.name!r} was deleted while it was defined; define it again")
    if not (changed := _evolution(stored, asked)):
        return _shown(stored), False
    evolved = await session.exec(update(LabelDefinitionRow).where(col(LabelDefinitionRow.id) == stored.id).values(**changed).returning(LabelDefinitionRow))
    return _shown(evolved.scalars().one()), True


async def _definition_row(session: AsyncSession, project: str, name: str, *, for_update: bool = False) -> LabelDefinitionRow | None:
    read = select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name)
    found = await session.exec(read.with_for_update() if for_update else read)
    return found.first()


async def definitions(session: AsyncSession, project: str) -> list[LabelDefinition]:
    """Every label ``project`` defines, by name."""
    found = await session.exec(select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project).order_by(col(LabelDefinitionRow.name)))
    return [_shown(row) for row in found.all()]


def judged_value(defined: LabelDefinition, *, kind: LabelScope, value: str | None) -> str | None:
    """``value`` if the label ``defined`` may carry it on an object of ``kind``.

    Raises:
        InvalidInputError: The label does not apply to the kind, the value does not suit the label's kind, or it cannot
            be shown as written (:func:`require_displayable`).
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
    """Attach the label ``name`` of ``project`` with ``value`` to the object, replacing the value it carried; the
    definition it was judged against, the value it carries, and the revision of the object's row it was written at.

    The definition is read under a key-share lock, so a delete of it waits for this transaction and then deletes the
    label with it. A table's row is read under the same lock, so its end waits too; a namespace's row is written if it
    holds none.

    Raises:
        InvalidInputError: The project defines no such label, or the value does not suit it (:func:`judged_value`).
        TableNotFoundError: The table's row is gone: the table ended.
        NamespaceNotFoundError: The namespace's row is gone.
        ConcurrentModificationError: The drift repair is judging the namespace (:func:`_require_unjudged`).
    """
    held = await session.exec(
        select(LabelDefinitionRow).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name).with_for_update(key_share=True)
    )
    if (defined_row := held.first()) is None:
        raise InvalidInputError(f"project {project!r} defines no label {name!r}; its admin defines it first")
    defined = _shown(defined_row)
    judged = judged_value(defined, kind=kind, value=value)
    key = uuid.UUID(object_uuid)
    if kind == "namespace":
        await session.exec(insert(GovernedObjectRow).values(object_uuid=key, kind="namespace").on_conflict_do_nothing())
    standing = await session.exec(
        select(GovernedObjectRow.revision, GovernedObjectRow.owed_step)
        .where(col(GovernedObjectRow.object_uuid) == key, col(GovernedObjectRow.kind) == kind)
        .with_for_update(key_share=True)
    )
    if (row := standing.first()) is None:
        raise (TableNotFoundError if kind == "table" else NamespaceNotFoundError)(f"{kind} not found: {object_name}")
    revision, owed = row
    _require_unjudged(kind, owed, object_name=object_name)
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
    await session.exec(written.on_conflict_do_update(index_elements=["object_uuid", "definition"], set_=replaced))
    return Attached(defined=defined, value=judged, revision=revision)


def _require_unjudged(kind: LabelScope, owed: str | None, *, object_name: str) -> None:
    """Refuse a label's write on a namespace whose row the drift repair's judgement holds: no label lands on a row its claim
    wrote, which the claim's withdrawal deletes (``namespace_judgements``). It holds for one request, at most a request's
    lease, so a retry lands.

    Raises:
        ConcurrentModificationError: It holds it.
    """
    if kind == "namespace" and owed == namespace_judgements.STEP:
        raise ConcurrentModificationError(f"namespace {object_name} is being judged by the drift repair; retry shortly")


async def take_back(session: AsyncSession, *, object_uuid: str, definition_uuid: str, revision: int) -> bool:
    """Take back the label of the definition ``definition_uuid`` from the namespace ``object_uuid``, which its name no
    longer holds, and the bare row the attach wrote for it, which holds nothing else: no protection, no drop and no step
    owed; whether the label was taken back. Only while the row is at ``revision``, the one the attach wrote the label at:
    a namespace a drop has marked is in the trash, where it keeps its labels for an undrop, and one its undrop restored
    since is at a later revision and carries its label as a standing namespace does, so its label stays in both."""
    key = uuid.UUID(object_uuid)
    as_attached = and_(
        col(GovernedObjectRow.object_uuid) == key,
        col(GovernedObjectRow.kind) == "namespace",
        col(GovernedObjectRow.dropped_at).is_(None),
        col(GovernedObjectRow.revision) == revision,
    )
    taken = await session.exec(
        delete(LabelRow)
        .where(col(LabelRow.object_uuid) == key, col(LabelRow.definition) == uuid.UUID(definition_uuid), exists().where(as_attached))
        .returning(col(LabelRow.definition))
    )
    if taken.first() is None:
        return False
    bare = and_(
        as_attached,
        ~col(GovernedObjectRow.protected),
        col(GovernedObjectRow.owed_step).is_(None),
        ~exists().where(col(LabelRow.object_uuid) == key),
    )
    await session.exec(delete(GovernedObjectRow).where(bare))
    return True


async def detach(session: AsyncSession, *, project: str, kind: LabelScope, object_uuid: str, object_name: str, name: str) -> bool:
    """Remove the label ``name`` of ``project`` from the object; whether it carried it.

    Raises:
        ConcurrentModificationError: The drift repair is judging the namespace (:func:`_require_unjudged`).
    """
    held = select(GovernedObjectRow.owed_step).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid)).with_for_update(key_share=True)
    _require_unjudged(kind, (await session.exec(held)).first(), object_name=object_name)
    defined = select(LabelDefinitionRow.id).where(col(LabelDefinitionRow.project) == project, col(LabelDefinitionRow.name) == name).scalar_subquery()
    removed = await session.exec(
        delete(LabelRow).where(col(LabelRow.object_uuid) == uuid.UUID(object_uuid), col(LabelRow.definition) == defined).returning(col(LabelRow.definition))
    )
    return removed.first() is not None


async def labels_of(session: AsyncSession, object_uuid: str) -> dict[str, str | None]:
    """The labels the object carries, by name, each with its value (``None`` for a marker)."""
    found = await session.exec(
        select(LabelDefinitionRow.name, LabelRow.value)
        .join(LabelDefinitionRow, col(LabelDefinitionRow.id) == col(LabelRow.definition))
        .where(col(LabelRow.object_uuid) == uuid.UUID(object_uuid))
        .order_by(col(LabelDefinitionRow.name))
    )
    return dict(found.all())


def _scope(kind: str) -> LabelScope:
    """A label row's kind, which its CHECK holds to the two a label applies to.

    Raises:
        TypeError: It holds neither.
    """
    match kind:
        case "table" | "namespace":
            return kind
        case _:
            raise TypeError(f"a label row names the kind {kind!r}, which no label applies to")


def _named_now() -> ColumnElement[str]:
    """A labelled object's name now: a table's row holds it, and a namespace is named by what its label recorded."""
    return func.coalesce(col(GovernedObjectRow.name), col(LabelRow.object_name))


async def carrying_namespaces(session: AsyncSession, project: str, *, name: str) -> list[Carrier]:
    """Each standing namespace that carries the label ``name`` of ``project``, with the name its label recorded and its
    row's revision, for its definition's delete to ask whether the name still holds it."""
    found = await session.exec(
        select(LabelRow.object_uuid, LabelRow.object_name, GovernedObjectRow.revision)
        .join(LabelDefinitionRow, col(LabelDefinitionRow.id) == col(LabelRow.definition))
        .join(GovernedObjectRow, col(GovernedObjectRow.object_uuid) == col(LabelRow.object_uuid))
        .where(
            col(LabelDefinitionRow.project) == project,
            col(LabelDefinitionRow.name) == name,
            col(LabelRow.kind) == "namespace",
            col(GovernedObjectRow.dropped_at).is_(None),
        )
        .order_by(col(LabelRow.object_uuid))
    )
    return [Carrier(uuid=str(object_uuid), name=object_name, revision=revision) for object_uuid, object_name, revision in found.all()]


async def _carriers(session: AsyncSession, defined: LabelDefinition) -> list[str]:
    """The names, as they are now, of the standing objects that carry the label ``defined``, ordered. An object in the
    trash keeps its labels for an undrop and is addressed by nobody meanwhile, so it does not hold the definition."""
    found = await session.exec(
        select(_named_now())
        .select_from(LabelRow)
        .join(GovernedObjectRow, col(GovernedObjectRow.object_uuid) == col(LabelRow.object_uuid))
        .where(col(LabelRow.definition) == uuid.UUID(defined.uuid), col(GovernedObjectRow.dropped_at).is_(None))
        .order_by(_named_now())
    )
    return [str(name) for name in found.all()]


async def delete_definition(session: AsyncSession, project: str, *, name: str, ended: Sequence[Carrier] = ()) -> LabelDefinition:
    """Delete the label ``name`` of ``project`` with every label attached under it, once no standing object carries it;
    the definition deleted. Its row is locked first, so a label attached at the same time is either counted or refused.

    ``ended`` names the namespaces among its carriers (:func:`carrying_namespaces`) that their names no longer hold: an
    attach that stopped before it could take its label back left it on a namespace that ended, which nobody can address to
    remove it, so it is taken back here before the carriers are counted, at the revision the carrier was read at
    (:func:`take_back`).

    Raises:
        LabelNotFoundError: The project defines no such label.
        NamespaceNotEmptyError: A standing object carries it, each named as it is named now.
    """
    row = await _definition_row(session, project, name, for_update=True)
    if row is None:
        raise LabelNotFoundError(f"label not found: {name}")
    deleted = _shown(row)
    for carrier in ended:
        await take_back(session, object_uuid=carrier.uuid, definition_uuid=deleted.uuid, revision=carrier.revision)
    if carried := await _carriers(session, deleted):
        named = ", ".join(carried[:_CARRIERS_NAMED])
        raise NamespaceNotEmptyError(f"label {name!r} is attached to {len(carried)} object(s) ({named}); remove it from each first")
    await session.exec(delete(LabelDefinitionRow).where(col(LabelDefinitionRow.id) == row.id))
    return deleted


def _listing_key(token: str) -> tuple[LabelScope, uuid.UUID]:
    """The kind and uuid a listing's page token names (``<kind>:<uuid>``).

    Raises:
        InvalidInputError: It names no labelled object's key.
    """
    kind, _, object_uuid = token.partition(":")
    try:
        return _scope(kind), uuid.UUID(object_uuid)
    except (TypeError, ValueError) as exc:
        raise InvalidInputError(f"page token {token!r} names no labelled object") from exc


async def labelled(session: AsyncSession, project: str, *, label: str | None, after: str | None, size: int) -> Sequence[LabelledObject]:
    """Up to ``size`` of ``project``'s standing labelled objects after the key ``after``, in the order of their kinds and
    uuids, each with every label it carries; with ``label``, only those carrying it. A keyset read on the project's own
    rows (``labels_listing``)."""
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
        return []
    labels = await session.exec(
        select(LabelRow.object_uuid, LabelDefinitionRow.name, LabelRow.value)
        .join(LabelDefinitionRow, col(LabelDefinitionRow.id) == col(LabelRow.definition))
        .where(col(LabelRow.project) == project, col(LabelRow.object_uuid).in_([object_uuid for _, object_uuid, _ in page]))
        .order_by(col(LabelDefinitionRow.name))
    )
    carried: dict[uuid.UUID, dict[str, str | None]] = {}
    for object_uuid, name, value in labels.all():
        carried.setdefault(object_uuid, {})[name] = value
    return [
        LabelledObject(
            key=f"{kind}:{object_uuid}",
            labels=ObjectLabelsResponse(kind=_scope(kind), id=str(name), uuid=str(object_uuid), labels=carried.get(object_uuid, {})),
        )
        for kind, object_uuid, name in page
    ]
