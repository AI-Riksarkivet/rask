"""The rows the commit reconciler works from: each commit's author, the commits about to be made, and how far it has read.

They are keyed by the table's uuid and deleted with its row, so a rename keeps them and a new table under the same name
inherits none. A re-announcement is signed only for the author recorded here (ADR 0187): the `rask.author` in a version's
transaction properties can be written by anyone who can put a manifest in the store.
"""

import hashlib
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Final

import sqlalchemy as sa
from lance_namespace import ConcurrentModificationError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Text, Uuid, any_, func, literal, tuple_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import Field, SQLModel, col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.naming import is_canonical_uuid
from lakehouse.records.governed_objects import hold_standing


__all__ = [
    "AuthorRecordedError",
    "CommitAuthor",
    "CommitAuthorRow",
    "CommitCaller",
    "CommitMarkRow",
    "CommitMarks",
    "CommitPendingRow",
    "InvalidTransactionUuidError",
    "PendingTable",
    "TableEndedError",
    "file_pending",
    "forget_authors",
    "lower_marks",
    "manifest_digest",
    "pending_tables",
    "raise_marks",
    "read_marks",
    "record_author",
    "recorded",
    "ref_key",
    "settle_pending",
]

_GOVERNED_OBJECT: Final = f"{SCHEMA}.governed_objects.object_uuid"
# Bind a list whose size the caller decides as one array: a statement takes at most 65,535 parameters, and Postgres refuses
# an `IN` list of pairs that nests too deep, at about 10,000.


class CommitAuthorRow(SQLModel, table=True):
    """The caller one commit was authorized for.

    The key holds the version beside the transaction uuid, because any reader of the table sees the uuid and could put a
    manifest carrying it at another version, and because a client that retries a commit on a later version keeps the uuid.
    """

    __tablename__ = "commit_authors"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    transaction_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    author: str = Field(sa_column=Column(Text, nullable=False))
    manifest: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))
    originator: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class CommitPendingRow(SQLModel, table=True):
    """One request's filing that it is about to commit to a table; the reconciler reads only the tables with one."""

    __tablename__ = "commit_pending"
    __table_args__ = (sa.Index("commit_pending_of_table", "table_uuid", "filed_at"), {"schema": SCHEMA})

    filing: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), nullable=False))
    location: str = Field(sa_column=Column(Text, nullable=False))
    filed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))


class CommitMarkRow(SQLModel, table=True):
    """How far the reconciler has read one ref of a table; see `CommitMarks`."""

    __tablename__ = "commit_marks"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, nullable=False))


class TableEndedError(ConcurrentModificationError):
    """The table ended while the request was served, and nothing was written for it."""


class InvalidTransactionUuidError(ValueError):
    """A transaction's uuid is not in canonical form."""


class AuthorRecordedError(Exception):
    """The transaction is already recorded at the version for another author or on another ref."""


class CommitCaller(BaseModel):
    """The caller one commit was authorized for, and the person that caller's request named."""

    model_config = ConfigDict(frozen=True)

    author: str
    #: The person the `x-lance-originator` header named. It says whom to tell and authorizes nothing.
    originator: str | None = None


class CommitAuthor(CommitCaller):
    """The caller one commit was authorized for, with the ref and version it was made at."""

    transaction_uuid: str
    #: The ref's `ref_key`.
    ref: str
    version: int
    #: The `manifest_digest` of the manifest the catalog judged, for a row written before the commit lands; `None` for one
    #: written afterwards. Another writer could read the uuid off the staged transaction and land other content first.
    manifest: str | None = None


def manifest_digest(manifest: bytes) -> str:
    """The SHA-256 of a manifest, in hex."""
    return hashlib.sha256(manifest).hexdigest()


def ref_key(branch: str | None, branch_identifier: str | None) -> str:
    """The key a ref's rows are kept under: empty for main, else `<branch>@<branch identifier>`.

    The identifier tells a recreated branch from the one deleted before it, whose version numbers it uses again.
    """
    return "" if branch is None else f"{branch}@{branch_identifier or ''}"


def _transaction(transaction_uuid: str) -> uuid.UUID:
    """Parse a transaction's uuid, refusing a second spelling, since a client chooses the string.

    Raises:
        InvalidTransactionUuidError: It is not a canonical uuid.
    """
    if not is_canonical_uuid(transaction_uuid):
        raise InvalidTransactionUuidError(f"transaction uuid {transaction_uuid!r} is not a canonical uuid")
    return uuid.UUID(transaction_uuid)


async def _require_standing(session: AsyncSession, table_uuid: str) -> uuid.UUID:
    """The table's key; its row cannot be deleted until the session's transaction ends.

    Raises:
        TableEndedError: The table's row is gone.
    """
    key = uuid.UUID(table_uuid)
    if not await hold_standing(session, key):
        raise TableEndedError(f"table {table_uuid} ended while this request was being served; describe it and retry")
    return key


async def record_author(
    session: AsyncSession, table_uuid: str, *, transaction_uuid: str, version: int, ref: str, author: str, manifest: str | None, originator: str | None = None
) -> bool:
    """Record whom a commit was authorized for; whether this call created the row.

    Recording the same author on the same ref again changes nothing: the row keeps the manifest and originator it has.

    Raises:
        InvalidTransactionUuidError: `transaction_uuid` is not a canonical uuid.
        AuthorRecordedError: The transaction is recorded at `version` for another author or on another ref.
        TableEndedError: The table's row is gone.
    """
    transaction = _transaction(transaction_uuid)
    table = await _require_standing(session, table_uuid)
    statement = (
        insert(CommitAuthorRow)
        .values(table_uuid=table, transaction_uuid=transaction, version=version, ref=ref, author=author, manifest=manifest, originator=originator)
        .on_conflict_do_nothing(index_elements=["table_uuid", "transaction_uuid", "version"])
        .returning(col(CommitAuthorRow.version))
    )
    # Two attempts: the row that refused the insert may be deleted before it is read, and the insert can then succeed.
    for _ in range(2):
        if (await session.exec(statement)).first() is not None:
            return True
        standing = await _author_row(session, table, transaction=transaction, version=version)
        if standing is None:
            continue
        if (standing.author, standing.ref) != (author, ref):
            raise AuthorRecordedError(f"transaction {transaction_uuid} of table {table_uuid} is recorded at version {version} for another commit")
        return False
    raise AuthorRecordedError(
        f"transaction {transaction_uuid} of table {table_uuid} at version {version} was recorded and forgotten while this request read it"
    )


async def _author_row(session: AsyncSession, table: uuid.UUID, *, transaction: uuid.UUID, version: int) -> CommitAuthorRow | None:
    found = await session.exec(
        select(CommitAuthorRow).where(
            col(CommitAuthorRow.table_uuid) == table, col(CommitAuthorRow.transaction_uuid) == transaction, col(CommitAuthorRow.version) == version
        )
    )
    return found.first()


async def recorded(session: AsyncSession, table_uuid: str, *, transaction_uuid: str, version: int, ref: str) -> CommitAuthor | None:
    """Whom a commit was authorized for; `None` when nothing is recorded for it on `ref`."""
    try:
        transaction = _transaction(transaction_uuid)
    except InvalidTransactionUuidError:
        return None
    found = await _author_row(session, uuid.UUID(table_uuid), transaction=transaction, version=version)
    if found is None or found.ref != ref:
        return None
    return CommitAuthor(
        author=found.author,
        originator=found.originator,
        transaction_uuid=transaction_uuid,
        ref=found.ref,
        version=found.version,
        manifest=found.manifest,
    )


async def forget_authors(session: AsyncSession, table_uuid: str, commits: Collection[tuple[str, int]]) -> None:
    """Delete the author rows of `commits`, each a transaction's uuid and the version it was recorded at."""
    keys = [(_transaction(transaction_uuid), version) for transaction_uuid, version in commits if is_canonical_uuid(transaction_uuid)]
    if not keys:
        return
    pairs = (
        func.unnest(literal([transaction for transaction, _ in keys], ARRAY(Uuid)), literal([version for _, version in keys], ARRAY(BigInteger)))
        .table_valued("transaction_uuid", "version")
        .render_derived()
    )
    await session.exec(
        delete(CommitAuthorRow).where(
            col(CommitAuthorRow.table_uuid) == uuid.UUID(table_uuid),
            tuple_(col(CommitAuthorRow.transaction_uuid), col(CommitAuthorRow.version)).in_(sa.select(pairs.c.transaction_uuid, pairs.c.version)),
        )
    )


class PendingTable(BaseModel):
    """One table with filings of commits about to be made."""

    model_config = ConfigDict(frozen=True)

    table_uuid: str
    #: Where the table was when a filing was made.
    location: str
    #: The filings old enough to remove with `settle_pending`.
    lapsed: list[uuid.UUID]


async def file_pending(session: AsyncSession, table_uuid: str, *, location: str) -> None:
    """File that a commit to the table at `location` is about to be made; do this before the commit can land.

    Raises:
        TableEndedError: The table's row is gone, so the commit must not be made.
    """
    table = await _require_standing(session, table_uuid)
    await session.exec(insert(CommitPendingRow).values(filing=uuid.uuid4(), table_uuid=table, location=location))


async def pending_tables(session: AsyncSession, *, lapse: timedelta) -> list[PendingTable]:
    """Every table with a filing, each with its filings older than `lapse` on the database's clock."""
    lapsed = func.array_agg(col(CommitPendingRow.filing)).filter(col(CommitPendingRow.filed_at) <= func.clock_timestamp() - lapse)
    found = await session.exec(
        select(col(CommitPendingRow.table_uuid), func.min(col(CommitPendingRow.location)), lapsed).group_by(col(CommitPendingRow.table_uuid))
    )
    return [PendingTable(table_uuid=str(table), location=location, lapsed=list(filings or [])) for table, location, filings in found.all()]


async def settle_pending(session: AsyncSession, filings: Collection[uuid.UUID]) -> None:
    """Remove `filings`, once their table has been read."""
    if filings:
        await session.exec(delete(CommitPendingRow).where(col(CommitPendingRow.filing) == any_(literal(list(filings), ARRAY(Uuid)))))


class CommitMarks(BaseModel):
    """For each ref of one table, by its `ref_key`, the version up to which nothing is left to announce."""

    model_config = ConfigDict(frozen=True)

    refs: dict[str, int] = {}


async def read_marks(session: AsyncSession, table_uuid: str) -> CommitMarks:
    """The table's marks."""
    found = await session.exec(select(CommitMarkRow).where(col(CommitMarkRow.table_uuid) == uuid.UUID(table_uuid)))
    return CommitMarks(refs={row.ref: row.version for row in found.all()})


async def raise_marks(session: AsyncSession, table_uuid: str, refs: Mapping[str, int]) -> None:
    """Raise each mark of `refs` to its version; one already higher is kept, so concurrent passes cannot undo each other.

    The caller must hold the table's row, or have written it in the same transaction.
    """
    if not refs:
        return
    rows = func.unnest(literal(list(refs), ARRAY(Text)), literal(list(refs.values()), ARRAY(BigInteger))).table_valued("ref", "version").render_derived()
    statement = insert(CommitMarkRow).from_select(["table_uuid", "ref", "version"], sa.select(literal(uuid.UUID(table_uuid), Uuid), rows.c.ref, rows.c.version))
    await session.exec(
        statement.on_conflict_do_update(
            index_elements=["table_uuid", "ref"], set_={"version": func.greatest(col(CommitMarkRow.version), statement.excluded.version)}
        )
    )


async def lower_marks(session: AsyncSession, table_uuid: str, confirmed: Mapping[str, int | None]) -> None:
    """Lower each mark that is above the version a re-read of its ref confirmed, and delete it for `None`.

    A mark is above its ref's head when the store was restored to an earlier point than this database. Left there, it would
    hide the versions committed next.
    """
    key = uuid.UUID(table_uuid)
    for ref, version in confirmed.items():
        if version is None:
            await session.exec(delete(CommitMarkRow).where(col(CommitMarkRow.table_uuid) == key, col(CommitMarkRow.ref) == ref))
            continue
        await session.exec(
            update(CommitMarkRow)
            .where(col(CommitMarkRow.table_uuid) == key, col(CommitMarkRow.ref) == ref, col(CommitMarkRow.version) > version)
            .values(version=version)
        )
