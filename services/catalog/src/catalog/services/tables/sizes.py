"""How many bytes a table's latest version takes, off its manifest and the files the catalog recorded at each commit.

Lance's own statistics leave blob bytes out, and the manifest names no blob file. The catalog recorded the size of every
file a commit added (`rask.committed_files`), so the store is never listed.
"""

from typing import Final, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.blobs import schema_has_blob
from catalog.services.table_claims import DoorTable
from lakehouse.storage.options import StorageOptions


__all__ = ["LatestFiles", "TableSize", "latest_files", "size_of"]


class LatestFiles(BaseModel):
    """The data files main's latest version names, each with the size its manifest gives, or `None` where it gives none."""

    model_config = ConfigDict(frozen=True)

    version: int
    #: Whether the version has a blob column, whose bytes may lie in files the manifest does not name.
    has_blobs: bool
    #: By path relative to the table's root.
    own: dict[str, int | None]
    #: The sizes of the data files that lie on another base, which the catalog records nothing about.
    elsewhere: list[int | None]


class TableSize(BaseModel):
    """What the latest version takes.

    `complete` is false when `bytes` may be too low: the catalog has no record of a data file, and the version has a blob
    column or its manifest gives no size for the file.
    """

    model_config = ConfigDict(frozen=True)

    version: int
    bytes: int
    blob_bytes: int
    complete: bool


def latest_files(table: DoorTable, so: StorageOptions) -> LatestFiles:
    """The data files of main's latest version. Blocking.

    Raises:
        TableNotFoundError: The name names no table.
        TableChangedError: The table changed since it was resolved.
        InvalidTableStateError: The table declares a base the catalog did not allow.
    """
    opened = table.open(so)
    files = [data_file for fragment in opened.get_fragments() for data_file in fragment.data_files()]
    return LatestFiles(
        version=opened.version,
        has_blobs=schema_has_blob(opened.schema),
        own={f"data/{file.path}": file.file_size_bytes for file in files if file.base_id is None},
        elsewhere=[file.file_size_bytes for file in files if file.base_id is not None],
    )


#: A blob file `data/<name>/<id>.blob` belongs to the data file `data/<name>.lance`. Two commits may have recorded one path,
#: as a restore does, and the first one's record is the file as it was committed.
_RECORDED: Final = text(
    'WITH named AS (SELECT unnest(CAST(:paths AS text[])) COLLATE "C" AS path),'
    " kept AS (SELECT DISTINCT ON (f.path) f.path, f.size, n.path AS data_file FROM rask.committed_files f"
    " JOIN named n ON n.path = CASE WHEN f.path LIKE 'data/%.blob' THEN 'data/' || split_part(f.path, '/', 2) || '.lance' ELSE f.path END"
    " WHERE f.table_uuid = :table ORDER BY f.path, f.recorded_at)"
    " SELECT CAST(coalesce(sum(size) FILTER (WHERE path = data_file), 0) AS bigint) AS data_bytes,"
    " CAST(coalesce(sum(size) FILTER (WHERE path <> data_file), 0) AS bigint) AS blob_bytes,"
    " ARRAY(SELECT path FROM named EXCEPT SELECT path FROM kept) AS unrecorded FROM kept"
)


async def size_of(session: AsyncSession, table_uuid: UUID, latest: LatestFiles) -> TableSize:
    """The size of the version `latest` was read from.

    A data file with no record counts at its manifest's size, and what blob files it has are not counted.
    """
    row = (await (await session.connection()).execute(_RECORDED, {"paths": list(latest.own), "table": table_uuid})).one()
    unrecorded = [latest.own[path] for path in cast("list[str]", row.unrecorded)] + latest.elsewhere
    return TableSize(
        version=latest.version,
        bytes=row.data_bytes + row.blob_bytes + sum(size or 0 for size in unrecorded),
        blob_bytes=row.blob_bytes,
        complete=not any(latest.has_blobs or size is None for size in unrecorded),
    )
