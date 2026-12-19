"""What each file a commit adds was when the catalog committed it, so an overwrite in place is found later ([[LH-419]]):
rows of ``rask.committed_files`` (revision 0038, ADR 0230 §4).

A writer's vend may put any object under the paths a commit needs (``table_layout.WRITER_PUT_GLOBS``), and a session
policy cannot refuse a put over an existing key, so a writer can replace a committed data, deletion, index or blob
sidecar file. Lance requires a published payload to stay immutable while a protected snapshot references it
(``lance_docs/lance/format/table/blob.md:282-285``) and checks none: measured on pylance 13.0.0, a same-size overwrite of a
data file is served silently. Every catalog commit therefore records, before its version lands, each file it adds under
the table's own root with the ETag and size the store answers, and each pass of the table reads every recorded file
again (``maintenance.services.committed_files``). A file a commit adds through a base is not recorded: no vend may put
there.

ONE ROW A FILE, keyed by the table's uuid (a rename moves none, a table created later under the name inherits none, ADR
0173 §8), the commit's transaction uuid, which a commit that loses its race shares with no other, and the file's path
relative to the table's root, so a branch's files are ``tree/<branch>/...``. The row sits under the table's row in
``rask.governed_objects``, so the table's ending deletes it. What is recorded is read before a stock commit's files are
judged, so a file replaced after that read is found, and one replaced before it is the file judged and committed. A file
the catalog writes itself is named by a uuid and replaced unseen only between its write and that read, a window this
record cannot close.

The catalog writes the rows; maintenance reads a table's in one query and forgets those of a commit no retained version
needs. Maintenance's role inserts none, so it cannot record a replaced file as the one committed.
"""

import uuid as uuids
from collections.abc import Collection, Sequence
from datetime import datetime

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Text, Uuid, any_, func, literal
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import Field, SQLModel, col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records.governed_objects import hold_standing
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions


__all__ = [
    "CommittedFile",
    "CommittedFileRow",
    "CommittedFiles",
    "as_stored",
    "forget",
    "of_table",
    "record",
]


class CommittedFile(BaseModel):
    """One file a commit added, as the store held it when the commit was recorded."""

    model_config = ConfigDict(frozen=True)

    #: Relative to the table's root.
    path: str
    identity: stored_objects.ObjectIdentity


class CommittedFiles(BaseModel):
    """Every file one commit added under its table's root."""

    model_config = ConfigDict(frozen=True)

    transaction_uuid: str
    files: list[CommittedFile]


class CommittedFileRow(SQLModel, table=True):
    """One file a commit added, shaped as revision 0038 creates it."""

    __tablename__ = "committed_files"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    transaction_uuid: uuids.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    path: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    etag: str = Field(sa_column=Column(Text, nullable=False))
    size: int = Field(sa_column=Column(BigInteger, nullable=False))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))


def as_stored(table_root: str, storage_options: StorageOptions, transaction_uuid: str, *, paths: Sequence[str]) -> CommittedFiles:
    """The files at ``paths`` under ``table_root`` (the store's own spelling of it) as the store holds them now.

    A path the store does not hold is left out: ``version/create`` refuses a commit naming one, and an object nobody
    wrote holds no committed bytes to replace.

    Raises:
        OSError: The store refused, or could not be reached for, a read.
    """
    found = stored_objects.identities(table_root, storage_options, paths)
    files = [CommittedFile(path=path, identity=found[path]) for path in paths if path in found]
    return CommittedFiles(transaction_uuid=transaction_uuid, files=files)


async def record(session: AsyncSession, table_uuid: str, *, committed: CommittedFiles) -> bool:
    """Record what one commit of the table ``table_uuid`` added; nothing for a commit that added no file. ``False`` when the
    table's row is gone, and nothing is written.

    A commit planned again after a lost race plans a transaction of its own; one recorded again under the same transaction
    keeps the identities it recorded first, as an author record keeps its manifest.
    """
    table = uuids.UUID(table_uuid)
    if not await hold_standing(session, table):
        return False
    if not committed.files:
        return True
    # Three array binds whatever the number of files: a bind a value refuses a commit of 13,108 files (psycopg's 65,535
    # parameters, measured on the suite's Postgres 19).
    files = (
        func.unnest(
            literal([file.path for file in committed.files], ARRAY(Text)),
            literal([file.identity.etag for file in committed.files], ARRAY(Text)),
            literal([file.identity.size for file in committed.files], ARRAY(BigInteger)),
        )
        .table_valued("path", "etag", "size")
        .render_derived()
    )
    rows = sa.select(literal(table, Uuid), literal(uuids.UUID(committed.transaction_uuid), Uuid), files.c.path, files.c.etag, files.c.size)
    statement = insert(CommittedFileRow).from_select(["table_uuid", "transaction_uuid", "path", "etag", "size"], rows)
    await session.exec(statement.on_conflict_do_nothing(index_elements=["table_uuid", "transaction_uuid", "path"]))
    return True


async def of_table(session: AsyncSession, table_uuid: str) -> list[CommittedFiles]:
    """Every commit of the table ``table_uuid`` that recorded what it added, its files in path order; one statement."""
    found = await session.exec(
        select(CommittedFileRow)
        .where(col(CommittedFileRow.table_uuid) == uuids.UUID(table_uuid))
        .order_by(col(CommittedFileRow.transaction_uuid), col(CommittedFileRow.path))
    )
    commits: dict[uuids.UUID, list[CommittedFile]] = {}
    for row in found.all():
        commits.setdefault(row.transaction_uuid, []).append(CommittedFile(path=row.path, identity=stored_objects.ObjectIdentity(etag=row.etag, size=row.size)))
    return [CommittedFiles(transaction_uuid=str(transaction), files=files) for transaction, files in commits.items()]


async def forget(session: AsyncSession, table_uuid: str, *, transaction_uuids: Collection[str]) -> None:
    """Delete the rows of the commits ``transaction_uuids`` of the table ``table_uuid``: once no retained version names
    their files and the store holds none of them, or once a commit is proven never to land, when no version names them
    whatever the store still holds ([[LH-564]])."""
    if not transaction_uuids:
        return
    await session.exec(
        delete(CommittedFileRow).where(
            col(CommittedFileRow.table_uuid) == uuids.UUID(table_uuid),
            col(CommittedFileRow.transaction_uuid) == any_(literal([uuids.UUID(transaction) for transaction in transaction_uuids], ARRAY(Uuid))),
        )
    )
