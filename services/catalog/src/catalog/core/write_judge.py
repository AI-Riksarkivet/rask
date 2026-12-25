"""The decision every write door asks for before it writes: the caller's grant, then the namespace's run rule.

The grant comes first, so a caller without it learns nothing about the namespace it named. A namespace may declare
`rask.requires_run = "true"` at create, which binds every namespace beneath it (ADR 0211): a write that adds data there
names the run that made it and the inputs it read, and a door that cannot carry a run is refused. Every named input must
be a table the caller may read, under the rule or not, or naming it would put it in the derived table's lineage.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Final, Literal

from lance_namespace import InternalError, InvalidInputError, UnsupportedOperationError
from pydantic import BaseModel, ConfigDict

from catalog.core.provenance_guard import RESERVED_METADATA_PREFIXES, is_reserved_key
from catalog.core.run_context import INPUTS_HEADER, INPUTS_PROPERTY, RUN_ID_HEADER, RUN_ID_PROPERTY, RunContext
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit


log = logging.getLogger(__name__)

#: The namespace property that declares the run rule: the one reserved key a namespace create may name.
REQUIRES_RUN_PROPERTY: Final = "rask.requires_run"

#: The one value the property takes.
REQUIRED: Final = "true"

#: The doors that add data and stamp the request's run into their commit.
STAMPING_DOORS: Final = frozenset({"create", "insert", "merge_insert"})

#: The doors that land data and carry no run into a commit.
UNSTAMPABLE_DATA_DOORS: Final = frozenset({"update", "add_columns", "register"})

#: Asks for one grant and raises the spec's error when the caller lacks it.
type RungCheck = Callable[["Rung"], Awaitable[None]]

#: Raises the spec's error unless every input of the run names a table the caller may read.
type InputsCheck = Callable[[RunContext], Awaitable[object]]

#: Reads the properties of the namespace with this name; `None` when there is none.
type NamespaceProperties = Callable[[list[str]], Awaitable[Mapping[str, str] | None]]


class Named(BaseModel):
    """A table or namespace by its name. Its grants belong to the object the name resolves to (ADR 0173)."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["table", "namespace"]
    segments: tuple[str, ...]
    #: Whether a name no live object holds resolves to the trashed object that held it.
    in_trash: bool = False


class Rung(BaseModel):
    """One relation asked on one object: a table or namespace by its name, or another object by its OpenFGA id."""

    model_config = ConfigDict(frozen=True)

    relation: str
    on: Named | str


class Write(BaseModel):
    """What a write door is about to do."""

    model_config = ConfigDict(frozen=True)

    #: The route's suffix: `insert`, `create`, `rename`.
    op: str
    #: The object written, by its name, for the audit.
    obj: str
    #: The grant the route declares; `None` for a vend, whose door has asked already.
    rung: Rung | None
    #: The table the write lands in, a rename's destination included.
    table: tuple[str, ...]
    #: The run the request names in its headers.
    run: RunContext | None = None
    #: The table a rename moves.
    moved_from: tuple[str, ...] = ()
    #: What the write also asks, after `rung`: a rename on the namespace its table lands in, a register on the warehouse
    #: whose bucket holds the files.
    also: Rung | None = None


class Judgement(BaseModel):
    """An allowed write, and whether it had to name a run. A write that adds no data to its namespace never has to."""

    model_config = ConfigDict(frozen=True)

    requires_run: bool


def declares_requires_run(properties: Mapping[str, str] | None) -> bool:
    """Whether a new namespace's `properties` declare the run rule.

    Raises:
        InvalidInputError: The property has another value than `"true"`, or another reserved key is named.
    """
    if not properties:
        return False
    reserved = sorted(key for key in properties if is_reserved_key(key) and key != REQUIRES_RUN_PROPERTY)
    if reserved:
        raise InvalidInputError(
            f"namespace properties under {', '.join(p + '*' for p in RESERVED_METADATA_PREFIXES)} are the platform's; refusing {', '.join(reserved)}"
        )
    if REQUIRES_RUN_PROPERTY not in properties:
        return False
    if properties[REQUIRES_RUN_PROPERTY] != REQUIRED:
        raise InvalidInputError(
            f"{REQUIRES_RUN_PROPERTY}={properties[REQUIRES_RUN_PROPERTY]!r} is refused: it is {REQUIRED!r}, or the namespace declares nothing"
        )
    return True


async def declared_on(properties: NamespaceProperties, namespace: Sequence[str]) -> bool:
    """Whether `namespace` itself declares the run rule; one that does not exist declares nothing.

    Raises:
        InternalError: The stored value is one the create door refuses. Allowing it would judge the write under no rule.
    """
    value = ((await properties(list(namespace))) or {}).get(REQUIRES_RUN_PROPERTY)
    if value is not None and value != REQUIRED:
        raise InternalError(f"namespace {list(namespace)!r} stores {REQUIRES_RUN_PROPERTY}={value!r}, which the create door refuses")
    return value is not None


async def requires_run(properties: NamespaceProperties, namespace: Sequence[str]) -> bool:
    """Whether `namespace` or any namespace above it declares the run rule."""
    # The first segment is the warehouse, which no door lets declare the rule.
    for depth in range(2, len(namespace) + 1):
        if await declared_on(properties, namespace[:depth]):
            return True
    return False


async def judge(
    op: Write,
    *,
    caller: str,
    check: RungCheck | None,
    inputs: InputsCheck,
    properties: NamespaceProperties,
    admits: Callable[[], Awaitable[None]],
) -> Judgement:
    """Allow `op` or refuse it with the spec's error, and audit the run rule's decision.

    Args:
        op: The write.
        caller: The caller's subject, for the audit.
        check: Asks for the grant; `None` when authorization is off.
        inputs: Judges the inputs the run names.
        properties: Reads a namespace's properties. Called only once every grant the write asks is held, and only for a
            write the run rule can refuse.
        admits: Raises where the warehouse takes no write. Called once every grant is held, since its refusal tells the
            warehouse's status, and before the audit, so that a write it refuses is not recorded as allowed.

    Raises:
        PermissionDeniedError: The caller lacks a grant the write asks, or `admits` refused it.
        UnauthenticatedError: Nobody is signed in and authorization is on.
        InvalidInputError: The write breaks the run rule, or names an input the caller may not read.
        UnsupportedOperationError: The door cannot carry the run the rule requires.
    """
    if check is not None:
        # Both before the run rule is read: its refusal would tell a caller without them that the namespace exists.
        for rung in (op.rung, op.also):
            if rung is not None:
                await check(rung)
    await admits()
    required = await _requires_run_for(properties, op.table) if _adds_data(op) else False
    try:
        await _judge_under_the_run_rule(op, required=required, inputs=inputs, properties=properties)
    except InvalidInputError, UnsupportedOperationError:
        # `check` audits its own denial.
        audit(AuditAction.WRITE_JUDGE, AuditOutcome.DENY, subject=caller, resource=op.obj, op=op.op, requires_run=str(required).lower())
        raise
    audit(AuditAction.WRITE_JUDGE, AuditOutcome.ALLOW, subject=caller, resource=op.obj, op=op.op, requires_run=str(required).lower())
    return Judgement(requires_run=required)


def _adds_data(op: Write) -> bool:
    """Whether `op` adds data to the namespace of its table. A rename does when it moves the table there from another."""
    if op.moved_from:
        return op.moved_from[:-1] != op.table[:-1]
    return op.op in STAMPING_DOORS or op.op in UNSTAMPABLE_DATA_DOORS


async def _judge_under_the_run_rule(op: Write, *, required: bool, inputs: InputsCheck, properties: NamespaceProperties) -> None:
    """Refuse `op` where the run rule does not admit it.

    Raises:
        InvalidInputError: A rename moves the table under the rule from outside it, or the write names no run or an input
            the caller may not read.
        UnsupportedOperationError: The door cannot carry a run, and one is required.
    """
    if op.moved_from and required and not await _requires_run_for(properties, op.moved_from):
        raise InvalidInputError(
            f"rename refused: moving a table into a namespace that requires a run ({REQUIRES_RUN_PROPERTY}) from one that does not "
            "places data there no run produced; write it there with the run that derives it"
        )
    if op.op in UNSTAMPABLE_DATA_DOORS and required:
        raise UnsupportedOperationError(
            f"{op.op} is refused under a namespace that requires a run ({REQUIRES_RUN_PROPERTY}): it cannot carry the run and inputs into "
            "a commit; write the rows with create, insert or merge_insert and the run in the request's Context"
        )
    if op.op in STAMPING_DOORS:
        await judge_run(op.run, required=required, inputs=inputs, names=f"the request's Context headers {RUN_ID_HEADER} and {INPUTS_HEADER}")


async def _requires_run_for(properties: NamespaceProperties, table: Sequence[str]) -> bool:
    return await requires_run(properties, table[:-1]) if len(table) > 1 else False


async def judge_run(run: RunContext | None, *, required: bool, inputs: InputsCheck, names: str) -> None:
    """Refuse a data write that names no run and inputs where they are `required`, or an input the caller may not read.

    `names` tells the caller where to put the run, in the refusal.

    Raises:
        InvalidInputError: The run or its inputs are missing, or `inputs` refused one.
    """
    if required and (run is None or not run.inputs):
        raise InvalidInputError(
            f"commit refused: a write under a namespace that requires a run names its run ({RUN_ID_PROPERTY}) and its inputs ({INPUTS_PROPERTY}) in {names}"
        )
    if run is not None and run.inputs:
        await inputs(run)
