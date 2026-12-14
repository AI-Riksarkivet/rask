"""What the catalog keeps beside a table's version log so that every committed version is announced ([[LH-497]]): rows
of its own database (revision 0037, ADR 0230 §4).

Three kinds, each a row under the table's row in ``rask.governed_objects`` and keyed by the table's uuid, so a rename
moves none, a table created later under the name inherits none (ADR 0173 §8), and the table's ending deletes them in the
statement that deletes its row:

- **The author the catalog authorized each commit for** (``rask.commit_authors``, ADR 0187). Every commit of an operation
  the doors announce that a catalog door makes or ``version/create`` admits records its verified caller, with the ref it
  was made on: the reconciler signs a re-announcement only for the author recorded for that transaction at that ref and
  version, never for the ``rask.author`` a version's transaction properties carry, which any writer that can put a final
  manifest can stamp. A transaction's uuid alone would not do: every reader of the table sees it, and a manifest put past
  every door can carry it again at another version. A stock client keeps its transaction's uuid when it stages the commit
  again on a later version, so each version has a row of its own, written once: the key is the create-if-absent, and one
  recorded for another caller or on another ref is never recorded again. A row written before its commit's finalize also
  names the manifest the catalog judged and finalizes (:func:`manifest_digest`): a writer past every door can read the
  uuid off the staged transaction and land that version first with other content, which then matches no row.
- **The commits a door was about to make** (``rask.commit_pending``, [[XC-204]]). A door files one before a commit it
  announces can land, naming the location its table is claimed at, so the reconciler reads the tables that took a commit
  since it last looked and no other. A filing is removed by the tick that read its table once it is older than the
  door's lease and the reconciler's grace together, on the database's clock.
- **The reconciler's mark** (``rask.commit_marks``): for each ref of the table, the highest version up to which no
  version is left to announce. A mark only rises (:func:`raise_marks`), so of two passes at once the lower never undoes
  the higher. A pass that finds a mark above its ref's head drops it and reads the ref again within its horizon, then
  keeps what that re-read confirmed (:func:`lower_marks`): a lower mark costs a re-read, never a skipped version. A
  supported restore puts the store and this database back to one point together (#907), so only a store restored alone
  leaves such a mark. A registered table's first mark is
  its register's, at each ref's head, written with the row that makes the table one the reconciler reads ([[LH-550]]).

A row is written only while its table's row stands (:func:`lakehouse.records.governed_objects.hold_standing`): a write
whose table ended meanwhile raises :class:`TableEndedError`, the spec's 409 code 14, and writes nothing.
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
#: Every caller-sized list a statement takes is ONE array bind, never a bind a member: psycopg refuses a statement past
#: 65,535 parameters, and Postgres one whose expanded ``IN`` list nests too deep (measured on the suite's Postgres
#: 19: 13,108 files of 5 binds each refused, and a ``(uuid, version) IN (...)`` of about 10,000 pairs).


class CommitAuthorRow(SQLModel, table=True):
    """The caller one commit was authorized for, shaped as revision 0037 creates it."""

    __tablename__ = "commit_authors"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    transaction_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    author: str = Field(sa_column=Column(Text, nullable=False))
    manifest: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))


class CommitPendingRow(SQLModel, table=True):
    """One door's filing that it is about to commit to a table, shaped as revision 0037 creates it."""

    __tablename__ = "commit_pending"
    __table_args__ = ({"schema": SCHEMA},)

    filing: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), nullable=False))
    location: str = Field(sa_column=Column(Text, nullable=False))
    filed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))


class CommitMarkRow(SQLModel, table=True):
    """One ref's mark, shaped as revision 0037 creates it."""

    __tablename__ = "commit_marks"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, nullable=False))


class TableEndedError(ConcurrentModificationError):
    """The table's row is gone: it ended while the request was served, and nothing was written for it (the spec's code
    14)."""


class InvalidTransactionUuidError(ValueError):
    """A transaction names a uuid that is not one in its canonical form, so no row is keyed by it."""


class AuthorRecordedError(Exception):
    """The transaction is recorded at the version already, for another author or on another ref: it names another
    caller's commit."""


class CommitAuthor(BaseModel):
    """The caller the catalog authorized one commit for, at the ref and version it was made for."""

    model_config = ConfigDict(frozen=True)

    author: str
    transaction_uuid: str
    #: The ref's key (:func:`ref_key`): ``""`` for main, else the branch and its incarnation.
    ref: str
    version: int
    #: The :func:`manifest_digest` of the manifest the catalog judged and finalizes, for a row written before its commit's
    #: finalize; ``None`` for one read off the version once it landed.
    manifest: str | None = None


def manifest_digest(manifest: bytes) -> str:
    """The SHA-256 a row names a manifest by, hex."""
    return hashlib.sha256(manifest).hexdigest()


def ref_key(branch: str | None, branch_identifier: str | None) -> str:
    """The key a ref's author rows and mark are kept under: ``""`` for main, else ``<branch>@<incarnation>``."""
    return "" if branch is None else f"{branch}@{branch_identifier or ''}"


def _transaction(transaction_uuid: str) -> uuid.UUID:
    """The key of ``transaction_uuid``, spelled as Lance mints a transaction's: a stock client chooses its own, and two
    spellings of one uuid must not key two rows.

    Raises:
        InvalidTransactionUuidError: It is not a canonical uuid.
    """
    if not is_canonical_uuid(transaction_uuid):
        raise InvalidTransactionUuidError(f"transaction uuid {transaction_uuid!r} is not a canonical uuid")
    return uuid.UUID(transaction_uuid)


async def _require_standing(session: AsyncSession, table_uuid: str) -> uuid.UUID:
    """The table's key, its row held against its ending for the rest of the session's transaction.

    Raises:
        TableEndedError: The table's row is gone.
    """
    key = uuid.UUID(table_uuid)
    if not await hold_standing(session, key):
        raise TableEndedError(f"table {table_uuid} ended while this request was being served; describe it and retry")
    return key


async def record_author(session: AsyncSession, table_uuid: str, *, transaction_uuid: str, version: int, ref: str, author: str, manifest: str | None) -> bool:
    """Record ``author`` as the caller the commit of ``transaction_uuid`` at ``version`` of the ref ``ref`` was authorized for,
    on the table ``table_uuid``, its manifest ``manifest`` (:class:`CommitAuthor`); whether this call created the row.

    Created only where none is recorded. Recording the same author on the same ref again is a retry and changes nothing:
    the row keeps the manifest it named, so a retry that lands other bytes matches it nowhere.

    Raises:
        InvalidTransactionUuidError: ``transaction_uuid`` is not a canonical uuid.
        AuthorRecordedError: The transaction is recorded at ``version`` for another author or on another ref.
        TableEndedError: The table's row is gone.
    """
    transaction = _transaction(transaction_uuid)
    table = await _require_standing(session, table_uuid)
    statement = (
        insert(CommitAuthorRow)
        .values(table_uuid=table, transaction_uuid=transaction, version=version, ref=ref, author=author, manifest=manifest)
        .on_conflict_do_nothing(index_elements=["table_uuid", "transaction_uuid", "version"])
        .returning(col(CommitAuthorRow.version))
    )
    # Twice at most: the row that refused the insert can be gone by the read (its twin's attempt forgot it), and the
    # record is then this request's to make.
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
    """The row of the commit of ``transaction_uuid`` at ``version`` of the ref ``ref``; ``None`` when none is kept, when the
    row names another ref, or when ``transaction_uuid`` is no canonical uuid, which no row is keyed by."""
    try:
        transaction = _transaction(transaction_uuid)
    except InvalidTransactionUuidError:
        return None
    found = await _author_row(session, uuid.UUID(table_uuid), transaction=transaction, version=version)
    if found is None or found.ref != ref:
        return None
    return CommitAuthor(author=found.author, transaction_uuid=transaction_uuid, ref=found.ref, version=found.version, manifest=found.manifest)


async def forget_authors(session: AsyncSession, table_uuid: str, commits: Collection[tuple[str, int]]) -> None:
    """Delete the author rows of ``commits``, each a transaction's uuid and the version it was recorded at, those kept."""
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
    """One table a door was about to commit to, as its filings read."""

    model_config = ConfigDict(frozen=True)

    table_uuid: str
    #: Where the table was claimed when a door filed.
    location: str
    #: The table's filings old enough to remove (:func:`settle_pending`).
    lapsed: list[uuid.UUID]


async def file_pending(session: AsyncSession, table_uuid: str, *, location: str) -> None:
    """File that a door is about to commit to the table ``table_uuid``, claimed at ``location``.

    Raises:
        TableEndedError: The table's row is gone, so the door must not commit.
    """
    table = await _require_standing(session, table_uuid)
    await session.exec(insert(CommitPendingRow).values(filing=uuid.uuid4(), table_uuid=table, location=location))


async def pending_tables(session: AsyncSession, *, lapse: timedelta) -> list[PendingTable]:
    """Every table a filing names, each with its filings older than ``lapse`` on the database's clock; one statement."""
    lapsed = func.array_agg(col(CommitPendingRow.filing)).filter(col(CommitPendingRow.filed_at) <= func.clock_timestamp() - lapse)
    found = await session.exec(
        select(col(CommitPendingRow.table_uuid), func.min(col(CommitPendingRow.location)), lapsed).group_by(col(CommitPendingRow.table_uuid))
    )
    return [PendingTable(table_uuid=str(table), location=location, lapsed=list(filings or [])) for table, location, filings in found.all()]


async def settle_pending(session: AsyncSession, filings: Collection[uuid.UUID]) -> None:
    """Remove the ``filings`` (:attr:`PendingTable.lapsed`)."""
    if filings:
        await session.exec(delete(CommitPendingRow).where(col(CommitPendingRow.filing) == any_(literal(list(filings), ARRAY(Uuid)))))


class CommitMarks(BaseModel):
    """For each ref of one table, the highest version up to which no version is left to announce: each is on the feed, is
    one no door announces, was counted unauthored, is past the horizon, or was committed before the table's register.

    A ref is keyed by :func:`ref_key`: a deleted and recreated branch restarts its numbering, so a mark kept for its
    earlier incarnation says nothing about the new one.
    """

    model_config = ConfigDict(frozen=True)

    refs: dict[str, int] = {}


async def read_marks(session: AsyncSession, table_uuid: str) -> CommitMarks:
    """The table's marks; none when it has none."""
    found = await session.exec(select(CommitMarkRow).where(col(CommitMarkRow.table_uuid) == uuid.UUID(table_uuid)))
    return CommitMarks(refs={row.ref: row.version for row in found.all()})


async def raise_marks(session: AsyncSession, table_uuid: str, refs: Mapping[str, int]) -> None:
    """Raise each mark of ``refs`` to its version, a mark already higher kept: of two passes at once, the lower never
    writes over the higher. The table's row is the caller's to hold, or to have written in the same transaction."""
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
    """Lower each mark of ``confirmed`` that stands above what a re-read of its ref confirmed to that version, and drop it
    where the re-read confirmed nothing (``None``): a version committed after it would otherwise be skipped."""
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
