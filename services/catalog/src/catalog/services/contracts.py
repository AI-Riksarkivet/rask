"""A table's data contract, an ODCS v3 document whose columns every commit must keep (ADR 0212).

The catalog enforces the schema part of ODCS and refuses a document that states anything else, so that a contract
promises no check that nobody runs. What each field holds a commit to:

- `required`: the column is non-nullable. Lance then refuses rows with a null.
- `primaryKey`: the column is in Lance's unenforced primary key. `unique` is accepted only on such a column.
- `physicalType`: the column's Arrow type as pyarrow writes it, such as `int64` or `timestamp[us, tz=UTC]`.
- `logicalType`: the column's Arrow type is one of that family.
- `properties`: the column is a struct, and each child is judged in the same way.
"""

import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Final, Literal

import pyarrow as pa
from lance_namespace import ConcurrentModificationError, InvalidInputError, InvalidTableStateError, UnsupportedOperationError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import primary_keys
from catalog.core.rows import ContractRow
from catalog.services.row_locks import waiting_at_most
from lakehouse.records.governed_objects import hold_standing


#: The ODCS keys that state a check on data or on time, which the catalog does not run.
UNENFORCED_KEYS: Final = frozenset({"quality", "slaProperties", "slaDefaultElement"})

_SEMVER: Final = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

type LogicalType = Literal["string", "date", "timestamp", "time", "number", "integer", "object", "array", "boolean"]


class Property(BaseModel):
    """One column the contract names."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=255)
    logicalType: LogicalType | None = None  # noqa: N815 — ODCS's own field name
    physicalType: str | None = Field(default=None, min_length=1, max_length=512)  # noqa: N815 — ODCS's own field name
    description: str | None = Field(default=None, max_length=4096)
    required: bool = False
    primaryKey: bool = False  # noqa: N815 — ODCS's own field name
    primaryKeyPosition: int | None = Field(default=None, ge=1)  # noqa: N815 — ODCS's own field name
    unique: bool = False
    properties: tuple[Property, ...] = ()

    @model_validator(mode="after")
    def _states_a_type(self) -> Property:
        if self.properties:
            if self.physicalType not in (None, "struct"):
                raise ValueError(f"property {self.name!r} has nested properties, so its physicalType is `struct` or absent")
        elif self.physicalType is None:
            raise ValueError(f"property {self.name!r} states no physicalType: the column's Arrow type, such as `int64` or `string`")
        if self.primaryKeyPosition is not None and not self.primaryKey:
            raise ValueError(f"property {self.name!r} gives a primaryKeyPosition and is no primaryKey")
        return self


class SchemaObject(BaseModel):
    """The table the contract describes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=255)
    physicalName: str | None = Field(default=None, max_length=1024)  # noqa: N815 — ODCS's own field name
    description: str | None = Field(default=None, max_length=4096)
    properties: tuple[Property, ...] = Field(min_length=1)


class Contract(BaseModel):
    """The part of an ODCS v3 data contract the catalog enforces. Any other field is refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    apiVersion: str = Field(pattern=r"^v3\.\d+\.\d+$")  # noqa: N815 — ODCS's own field name
    kind: Literal["DataContract"]
    id: str = Field(min_length=1, max_length=255)
    version: str = Field(pattern=_SEMVER.pattern)
    status: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=255)
    tenant: str | None = Field(default=None, max_length=255)
    domain: str | None = Field(default=None, max_length=255)
    dataProduct: str | None = Field(default=None, max_length=255)  # noqa: N815 — ODCS's own field name
    tags: tuple[str, ...] = ()
    #: ODCS's `schema`, which is already a method of `BaseModel`.
    table: tuple[SchemaObject, ...] = Field(alias="schema", min_length=1, max_length=1)

    @property
    def major(self) -> int:
        return int(self.version.split(".", 1)[0])

    @property
    def ordered(self) -> tuple[int, int, int]:
        major, minor, patch = (int(part) for part in self.version.split("."))
        return major, minor, patch

    def columns(self) -> dict[str, Property]:
        """Every column the contract names, by its path (`user.email` for a struct's child)."""
        return dict(_walk(self.table[0].properties, ""))

    def document(self) -> dict[str, Any]:
        """The contract under ODCS's own field names."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)


def _walk(properties: tuple[Property, ...], prefix: str) -> Iterator[tuple[str, Property]]:
    for prop in properties:
        path = f"{prefix}{prop.name}"
        yield path, prop
        yield from _walk(prop.properties, f"{path}.")


def _unenforced(node: object, path: str) -> Iterator[str]:
    if isinstance(node, Mapping):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if key in UNENFORCED_KEYS:
                yield here
            else:
                yield from _unenforced(value, here)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _unenforced(item, f"{path}[{index}]")


def _holding_nul(node: object, path: str) -> Iterator[str]:
    if isinstance(node, str):
        if "\x00" in node:
            yield path or "the document"
    elif isinstance(node, Mapping):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            yield from (here,) if "\x00" in str(key) else _holding_nul(value, here)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _holding_nul(item, f"{path}[{index}]")


def parsed(document: Mapping[str, Any]) -> Contract:
    """Parse and check a contract document.

    Raises:
        UnsupportedOperationError: The document states a quality rule, a service-level property, or `unique` on a
            column outside the primary key.
        InvalidInputError: The document is not a contract of the enforced subset, or holds a NUL character, which
            Postgres does not store.
    """
    if held := sorted(_holding_nul(document, "")):
        raise InvalidInputError(f"the contract holds a NUL character at {', '.join(held)}, which the catalog's database does not store")
    if promised := sorted(_unenforced(document, "")):
        raise UnsupportedOperationError(
            f"the contract states {', '.join(promised)}: a quality or service-level rule is a check on data or on time, and the catalog "
            "checks a contract's schema on every commit and nothing else. Remove the rule; a pipeline that vets its data tags the version it vetted"
        )
    try:
        contract = Contract.model_validate(document)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()[:8])
        raise InvalidInputError(f"not an ODCS v3 contract of the subset this catalog enforces ({problems})") from exc
    if loose := sorted(path for path, prop in contract.columns().items() if prop.unique and not prop.primaryKey):
        raise UnsupportedOperationError(
            f"the contract states `unique` on {', '.join(loose)}, which is no primaryKey: the catalog refuses a repeated value only of the table's primary key"
        )
    return contract


def _field_at(schema: pa.Schema, path: str) -> pa.Field | None:
    head, *rest = path.split(".")
    if head not in schema.names:
        return None
    field = schema.field(head)
    for name in rest:
        if not pa.types.is_struct(field.type) or field.type.get_field_index(name) < 0:
            return None
        field = field.type.field(name)
    return field


#: The pyarrow predicates of the Arrow types each ODCS logical type names.
_FAMILIES: Final[Mapping[LogicalType, tuple[Callable[[pa.DataType], bool], ...]]] = frozendict(
    {
        "string": (pa.types.is_string, pa.types.is_large_string, pa.types.is_string_view),
        "integer": (pa.types.is_integer,),
        "number": (pa.types.is_integer, pa.types.is_floating, pa.types.is_decimal),
        "boolean": (pa.types.is_boolean,),
        "date": (pa.types.is_date,),
        "timestamp": (pa.types.is_timestamp,),
        "time": (pa.types.is_time,),
        "object": (pa.types.is_struct, pa.types.is_map),
        "array": (pa.types.is_list, pa.types.is_large_list, pa.types.is_fixed_size_list),
    }
)


def _in_family(logical: LogicalType, data_type: pa.DataType) -> bool:
    return any(names(data_type) for names in _FAMILIES[logical])


def violations(contract: Contract, schema: pa.Schema) -> list[str]:
    """What `schema` breaks of `contract`, one sentence for each breach. A renamed column reads as a missing one."""
    found: list[str] = []
    key = primary_keys.declared_key(schema)
    for path, prop in contract.columns().items():
        field = _field_at(schema, path)
        if field is None:
            found.append(f"column {path!r} is gone (dropped or renamed)")
            continue
        if prop.properties:
            if not pa.types.is_struct(field.type):
                found.append(f"column {path!r} is {field.type}, and the contract states a struct")
        elif str(field.type) != prop.physicalType:
            found.append(f"column {path!r} is {field.type}, and the contract states {prop.physicalType}")
        if prop.logicalType is not None and not _in_family(prop.logicalType, field.type):
            found.append(f"column {path!r} is {field.type}, which is no {prop.logicalType}, the contract's logicalType")
        if prop.required and field.nullable:
            found.append(f"column {path!r} is nullable, and the contract states it required")
        if prop.primaryKey and path not in key:
            found.append(f"column {path!r} is no field of the table's primary key, and the contract states it one")
        elif prop.primaryKey and prop.primaryKeyPosition is not None and key.index(path) + 1 != prop.primaryKeyPosition:
            found.append(f"column {path!r} is at position {key.index(path) + 1} of the table's primary key, and the contract states {prop.primaryKeyPosition}")
    return found


def require_kept(contract: Contract | None, before: pa.Schema | None, after: pa.Schema, *, door: str) -> None:
    """Refuse a commit that adds a breach of the table's contract.

    A breach the table already had does not block its writers. A table can have one when its contract was set while a
    commit landed, or on a branch cut from a version older than the contract.

    Args:
        contract: The table's contract, or `None` where it has none.
        before: The schema of the version the commit follows.
        after: The schema the commit makes.
        door: The name of the operation, for the message.

    Raises:
        InvalidTableStateError: `after` breaks the contract where `before` kept it.
    """
    if contract is None:
        return
    already = set(violations(contract, before)) if before is not None else set()
    if broken := [violation for violation in violations(contract, after) if violation not in already]:
        raise InvalidTableStateError(
            f"{door}: the commit breaks the table's data contract {contract.id!r} version {contract.version}: {'; '.join(broken)}. "
            "A breaking change is made by setting a contract that allows it, under a higher major version, and committing after"
        )


class ContractRecord(BaseModel):
    """A table's contract as stored. `version` counts the row's changes; the contract's own version is in `document`."""

    model_config = ConfigDict(frozen=True)

    table_uuid: str
    document: dict[str, Any]
    version: int
    set_by: str | None = None
    set_at: AwareDatetime

    def contract(self) -> Contract:
        return Contract.model_validate(self.document)


def _breaks(standing: Contract, asked: Contract) -> list[str]:
    """The promises of `standing` that `asked` drops."""
    now = asked.columns()
    lost: list[str] = []
    for path, prop in standing.columns().items():
        new = now.get(path)
        if new is None:
            lost.append(f"{path} is no longer named")
        elif (new.physicalType, bool(new.properties)) != (prop.physicalType, bool(prop.properties)):
            lost.append(f"{path} changes type")
        elif (prop.required and not new.required) or (prop.primaryKey and not new.primaryKey):
            lost.append(f"{path} is no longer {'required' if prop.required and not new.required else 'a primaryKey'}")
    return lost


def require_evolves(standing: Contract | None, asked: Contract) -> None:
    """Refuse a new contract whose version does not fit its change.

    Raises:
        InvalidInputError: The document changed without a higher version, or drops a promise without a higher major
            version.
    """
    if standing is None or standing.document() == asked.document():
        return
    if asked.ordered <= standing.ordered:
        raise InvalidInputError(f"the table holds contract version {standing.version}; a changed contract carries a higher version than {asked.version}")
    if (lost := _breaks(standing, asked)) and asked.major <= standing.major:
        raise InvalidInputError(
            f"the contract takes back what version {standing.version} promises ({'; '.join(lost)}), which is a breaking change: "
            f"give it a major version above {standing.major}"
        )


_COLUMNS: Final = (col(ContractRow.table_uuid), col(ContractRow.document), col(ContractRow.version), col(ContractRow.set_by), col(ContractRow.set_at))


def _record(row: Mapping[str, Any]) -> ContractRecord:
    return ContractRecord.model_validate({**row, "table_uuid": str(row["table_uuid"])})


async def held(session: AsyncSession, table_uuid: str) -> ContractRecord | None:
    """The table's contract, or `None`."""
    row = (await session.exec(select(ContractRow).where(col(ContractRow.table_uuid) == uuid.UUID(table_uuid)))).first()
    return None if row is None else _record(row.model_dump())


async def keep(
    session: AsyncSession, table_uuid: str, *, contract: Contract, document: Mapping[str, Any], actor: str | None, seen: ContractRecord | None
) -> ContractRecord:
    """Store `contract` as the table's. Of two sets made at once, one lands and the other is refused.

    Args:
        session: The transaction `seen` was read in.
        table_uuid: The table.
        contract: The parsed contract.
        document: What it was parsed from, which is stored and answered as it was sent.
        actor: Who sets it.
        seen: The contract the table had when this transaction read it, or `None`.

    Raises:
        InvalidInputError: The contract's version does not fit its change (`require_evolves`).
        ConcurrentModificationError: The table was dropped, the contract changed after `seen` was read, or another
            request held the table's row for too long.
    """
    require_evolves(seen.contract() if seen is not None else None, contract)
    key = uuid.UUID(table_uuid)
    if seen is None:
        statement = (
            insert(ContractRow)
            .values(table_uuid=key, document=dict(document), version=1, set_by=actor)
            .on_conflict_do_nothing(index_elements=["table_uuid"])
            .returning(*_COLUMNS)
        )
    else:
        statement = (
            update(ContractRow)
            .where(col(ContractRow.table_uuid) == key, col(ContractRow.version) == seen.version)
            .values(document=dict(document), version=seen.version + 1, set_by=actor, set_at=func.now())
            .returning(*_COLUMNS)
        )
    # Another set may hold the table's row while it reads the table from the store, so the wait is bounded.
    async with waiting_at_most(session, what=f"the contract of table {table_uuid}"):
        if not await hold_standing(session, key):
            raise ConcurrentModificationError(f"table {table_uuid} ended while its contract was set; nothing was set")
        row = (await session.exec(statement)).mappings().first()
    if row is None:
        raise ConcurrentModificationError(f"the contract of table {table_uuid} changed while it was set; set it again")
    return _record(row)


async def forget(session: AsyncSession, table_uuid: str) -> ContractRecord | None:
    """Delete the table's contract and return it, or `None` where it had none."""
    deleted = await session.exec(delete(ContractRow).where(col(ContractRow.table_uuid) == uuid.UUID(table_uuid)).returning(*_COLUMNS))
    row = deleted.mappings().first()
    return None if row is None else _record(row)
