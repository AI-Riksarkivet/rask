"""The ETag and size of each file a commit added, so that a later overwrite in place is found (`rask.committed_files`).

A writer's credential can put an object over a committed file, and no session policy can refuse that. Lance requires
published files to stay unchanged (`lance_docs/lance/format/table/blob.md`) and does not check it: pylance 13.0.0 serves
an overwritten data file of the same size without an error. The catalog therefore records each file before the commit's
version lands, and maintenance compares them later. A file added through a base path is not recorded.

Read a commit's files here before judging them. A file replaced after this read is found later, and one replaced before it
is the file that was judged. Only the catalog's database role may insert these rows, so maintenance cannot record a
replaced file as the committed one.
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
    """One file a commit added. It is deleted with the table's row."""

    __tablename__ = "committed_files"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    transaction_uuid: uuids.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    path: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    etag: str = Field(sa_column=Column(Text, nullable=False))
    size: int = Field(sa_column=Column(BigInteger, nullable=False))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))


def as_stored(table_root: str, storage_options: StorageOptions, transaction_uuid: str, *, paths: Sequence[str]) -> CommittedFiles:
    """The files at `paths` under `table_root`, as the store holds them now. A path the store does not hold is left out.

    Raises:
        OSError: The store refused a read or could not be reached.
    """
    found = stored_objects.identities(table_root, storage_options, paths)
    files = [CommittedFile(path=path, identity=found[path]) for path in paths if path in found]
    return CommittedFiles(transaction_uuid=transaction_uuid, files=files)


async def record(session: AsyncSession, table_uuid: str, *, committed: CommittedFiles) -> bool:
    """Record what one commit of a table added; `False`, with nothing written, when the table's row is gone.

    Recording the same transaction again keeps what was recorded first.
    """
    table = uuids.UUID(table_uuid)
    if not await hold_standing(session, table):
        return False
    if not committed.files:
        return True
    # Three arrays, because a statement carries at most 65,535 parameters and a commit may add more files than that allows.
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
    """What each recorded commit of a table added, each commit's files in path order."""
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
    """Delete the rows of a table's commits.

    Forget a commit only once no retained version names its files and the store holds none of them, or once it is proven
    that the commit will never land.
    """
    if not transaction_uuids:
        return
    await session.exec(
        delete(CommittedFileRow).where(
            col(CommittedFileRow.table_uuid) == uuids.UUID(table_uuid),
            col(CommittedFileRow.transaction_uuid) == any_(literal([uuids.UUID(transaction) for transaction in transaction_uuids], ARRAY(Uuid))),
        )
    )
