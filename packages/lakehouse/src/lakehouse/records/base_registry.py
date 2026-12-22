"""The foreign base paths each table may declare, as the catalog recorded them (`rask.base_records`, `rask.base_entries`).

A manifest's own base list proves nothing: whoever may write a table can commit a base naming any path, and would then
read another table's rows through it. Judge every declared base with `judge_base` against this record, which only the
catalog writes.

A record is keyed by the table's decoded location (`table_rows.claimed_path`) and not by its uuid, because it outlives the
table's row: a deregister leaves the bytes and their record in place. A table with no foreign base still has a record, and
the register door reads that it exists.

Every function that takes a `Database` blocks. Call it from a thread.
"""

import logging
from collections.abc import Callable, Sequence
from enum import StrEnum
from functools import partial
from typing import Final

import psycopg
from lance_namespace import ConcurrentModificationError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Text, delete, tuple_
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field as SQLField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA, Database
from lakehouse.lancekit.base_refs import key_uri, location_in_store, names_a_location, normalise, store_of
from lakehouse.lancekit.features import BasePathRef
from lakehouse.records import clone_sources, table_rows
from lakehouse.storage.options import StorageOptions


__all__ = [
    "BaseClaim",
    "BaseEntryRow",
    "BaseJudgement",
    "BaseOrigin",
    "BaseRecord",
    "BaseRecordRow",
    "BaseRole",
    "BaseStanding",
    "RecordedBase",
    "claim_bases",
    "clone_source_locations",
    "forget_base_record",
    "is_own",
    "judge_base",
    "judge_bases",
    "read_base_record",
    "record_at",
    "release_claim",
    "release_clone_sources",
]


log = logging.getLogger(__name__)

#: Postgres's code for a foreign key violation.
_NO_RECORD: Final = "23503"


class BaseRole(StrEnum):
    """What a recorded base is for, which decides what may be done with it."""

    #: Holds external blobs the table points at; readable, and never a base for data files.
    EXTERNAL_BLOB = "external_blob"
    #: Holds data files of the table's fragments.
    DATA = "data"
    #: Another table's root that this one reads through, as a clone does.
    DERIVED_FROM = "derived_from"


class BaseOrigin(StrEnum):
    """Which catalog door wrote the entry."""

    CREATE = "create"
    REGISTER = "register"


class RecordedBase(BaseModel):
    """One base the catalog allowed for one table."""

    model_config = ConfigDict(frozen=True)

    #: The base's location, normalised, so it carries no scheme.
    path: str
    #: The store the base is in (`base_refs.store_of`); read from `path` as spelled when none is given. The same path in
    #: another store is another location.
    store: str = ""
    role: BaseRole
    is_dataset_root: bool = False
    #: The manifest's alias for the base, for an operator to read.
    name: str | None = None
    origin: BaseOrigin
    #: The normalised root of the table this one derives from, for `DERIVED_FROM`.
    source_table: str | None = None
    #: The source version a `DERIVED_FROM` clone reads and the branch it is on, `None` for main. The clone's first
    #: transaction says it too, but that one expires.
    version: int | None = None
    branch: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _the_store_its_spelling_names(cls, data: object) -> object:
        """Read `store` from `path` before normalising drops the scheme. A path that names no store must come with one."""
        if not isinstance(data, dict) or data.get("store") or not isinstance(path := data.get("path"), str):
            return data
        if "://" not in path and not path.startswith("/"):
            raise ValueError(f"{path!r} names no store: spell it as a URI or an absolute path, or give its store")
        return {**data, "store": store_of(path)}

    @field_validator("path", "source_table")
    @classmethod
    def _a_location(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not names_a_location(value):
            raise ValueError(f"{value!r} does not name one location: a segment decodes to nothing, '.', '..', a control character, a '?' or a new separator")
        return normalise(value)

    @property
    def identity(self) -> tuple[str, str, bool, BaseRole]:
        """What makes two entries the same base. Neither `origin` nor `name` does."""
        return self.path, self.store, self.is_dataset_root, self.role


class BaseRecordRow(SQLModel, table=True):
    """That the catalog wrote a record for the table at `location`."""

    __tablename__ = "base_records"
    __table_args__ = ({"schema": SCHEMA},)

    #: Decoded, with no trailing slash.
    location: str = SQLField(sa_column=Column(Text(collation="C"), primary_key=True))


class BaseEntryRow(SQLModel, table=True):
    """One base of one record, keyed by the record and `RecordedBase.identity`."""

    __tablename__ = "base_entries"
    __table_args__ = ({"schema": SCHEMA},)

    location: str = SQLField(sa_column=Column(Text(collation="C"), ForeignKey(f"{SCHEMA}.base_records.location", ondelete="CASCADE"), primary_key=True))
    path: str = SQLField(sa_column=Column(Text(collation="C"), primary_key=True))
    store: str = SQLField(sa_column=Column(Text(collation="C"), primary_key=True))
    is_dataset_root: bool = SQLField(sa_column=Column(Boolean, primary_key=True))
    role: str = SQLField(sa_column=Column(Text, primary_key=True))
    name: str | None = SQLField(default=None, sa_column=Column(Text, nullable=True))
    origin: str = SQLField(sa_column=Column(Text, nullable=False))
    source_table: str | None = SQLField(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    version: int | None = SQLField(default=None, sa_column=Column(BigInteger, nullable=True))
    branch: str | None = SQLField(default=None, sa_column=Column(Text, nullable=True))


class BaseRecord(BaseModel):
    """Every base the catalog allowed for the table at `location`."""

    #: The path the table's location decodes to (`table_rows.claimed_path`).
    location: str
    #: An entry of a live table leaves only when the write that added it failed.
    entries: list[RecordedBase] = Field(default_factory=list)


class BaseClaim(BaseModel):
    """What one `claim_bases` call changed, which `release_claim` undoes."""

    #: The decoded path the record is keyed by.
    location: str
    #: Whether this call created the record.
    created: bool
    #: The entries this call added or moved to another version.
    added: list[RecordedBase] = Field(default_factory=list)


class BaseStanding(StrEnum):
    """Why a declared base may be honoured, or that nothing says it may."""

    #: Inside the table's own root: a branch, or a clone within the same root.
    OWN = "own"
    #: Inside an external blob base the operator configured, and not declared as a dataset root.
    CONFIGURED = "configured"
    #: Named by the table's base record.
    RECORDED = "recorded"
    #: None of the above. Refuse it.
    UNRECORDED = "unrecorded"


class BaseJudgement(BaseModel):
    """The standing of one declared base, and the record entry that gave it, if one did."""

    ref: BasePathRef
    standing: BaseStanding
    entry: RecordedBase | None = None


def _entry(row: BaseEntryRow) -> RecordedBase:
    return RecordedBase.model_validate(row.model_dump(exclude={"location"}))


async def record_at(session: AsyncSession, location: str) -> BaseRecord | None:
    """The record of the table at `location`, in any spelling, or `None` when the catalog wrote none."""
    key = table_rows.claimed_path(location)
    if await session.get(BaseRecordRow, key) is None:
        return None
    found = await session.exec(select(BaseEntryRow).where(col(BaseEntryRow.location) == key).order_by(col(BaseEntryRow.path), col(BaseEntryRow.role)))
    return BaseRecord(location=key, entries=[_entry(row) for row in found.all()])


def read_base_record(database: Database, location: str) -> BaseRecord | None:
    """`record_at`, from a thread.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(record_at, location=location))


def _distinct(entries: Sequence[RecordedBase]) -> list[RecordedBase]:
    seen: set[tuple[str, str, bool, BaseRole]] = set()
    kept: list[RecordedBase] = []
    for entry in entries:
        if entry.identity not in seen:
            seen.add(entry.identity)
            kept.append(entry)
    return kept


async def _claim(session: AsyncSession, location: str, entries: Sequence[RecordedBase]) -> BaseClaim:
    """Create the record if it is absent, add the entries it lacks, and replace those held at another version or branch.

    A clone registered again at a location may read another version of its source, so its entry is replaced whole.

    Raises:
        ConcurrentModificationError: Another request deleted the record meanwhile.
    """
    made = await session.exec(insert(BaseRecordRow).values(location=location).on_conflict_do_nothing().returning(col(BaseRecordRow.location)))
    created = made.first() is not None
    if not entries:
        return BaseClaim(location=location, created=created)
    statement = insert(BaseEntryRow).values([{"location": location, **entry.model_dump(mode="json")} for entry in entries])
    excluded = statement.excluded
    statement = statement.on_conflict_do_update(
        index_elements=["location", "path", "store", "is_dataset_root", "role"],
        set_={column: excluded[column] for column in ("name", "origin", "source_table", "version", "branch")},
        where=tuple_(col(BaseEntryRow.version), col(BaseEntryRow.branch)).is_distinct_from(tuple_(excluded.version, excluded.branch)),
    ).returning(col(BaseEntryRow.path), col(BaseEntryRow.store), col(BaseEntryRow.is_dataset_root), col(BaseEntryRow.role))
    try:
        written = await session.exec(statement)
    except sa_exc.IntegrityError as exc:
        # The record stood when the first statement ran, and was forgotten before this one.
        if isinstance(exc.orig, psycopg.Error) and exc.orig.sqlstate == _NO_RECORD:
            raise ConcurrentModificationError(f"what the catalog records of {location} was removed while a table was made there; retry the request") from exc
        raise
    changed = {(path, store, is_root, BaseRole(role)) for path, store, is_root, role in written.all()}
    return BaseClaim(location=location, created=created, added=[entry for entry in entries if entry.identity in changed])


def claim_bases(database: Database, location: str, entries: Sequence[RecordedBase]) -> BaseClaim:
    """Make sure the record of the table at `location` holds every entry, and return what this call changed.

    Call it with no entries too, so that a table without a foreign base has a record.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was claimed.
        ConcurrentModificationError: Another request deleted the record meanwhile; nothing was claimed.
        CommitOutcomeUnknownError: The commit may have applied.
    """
    return database.write_blocking(partial(_claim, location=table_rows.claimed_path(location), entries=_distinct(entries)))


async def _release(session: AsyncSession, claim: BaseClaim) -> None:
    if claim.created:
        await session.exec(delete(BaseRecordRow).where(col(BaseRecordRow.location) == claim.location))
        return
    identities = [(entry.path, entry.store, entry.is_dataset_root, entry.role.value) for entry in claim.added]
    await session.exec(
        delete(BaseEntryRow).where(
            col(BaseEntryRow.location) == claim.location,
            tuple_(col(BaseEntryRow.path), col(BaseEntryRow.store), col(BaseEntryRow.is_dataset_root), col(BaseEntryRow.role)).in_(identities),
        )
    )


def release_claim(database: Database, claim: BaseClaim) -> None:
    """Undo a claim whose write never landed: delete the record it created, or the entries it added.

    A record this claim created goes whole, even when another claim has added to it since, and an entry it moved to another
    version is removed and not moved back. Either way a base becomes unrecorded and is refused, which is the safe side.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was released.
        CommitOutcomeUnknownError: The commit may have applied.
    """
    if claim.created or claim.added:
        database.write_blocking(partial(_release, claim=claim))


async def _forget(session: AsyncSession, location: str) -> bool:
    gone = await session.exec(delete(BaseRecordRow).where(col(BaseRecordRow.location) == location).returning(col(BaseRecordRow.location)))
    return gone.first() is not None


def forget_base_record(database: Database, location: str, *, uuid: str | None, storage_options: StorageOptions) -> bool:
    """Remove the record of a table whose bytes are gone; `False` when there was none.

    A record left behind would allow its bases to whatever is written at the location next. The clone's tags on its source
    tables are deleted first, because only the record lists those sources, so a failure leaves the record for a retry.

    When another table's row holds the location by now, the record is that table's: nothing is removed.

    Args:
        database: The catalog's database.
        location: Where the table was.
        uuid: The table that ended, `None` for one that never had a row.
        storage_options: The options that reach the source tables.

    Raises:
        OSError: The store refused to read or delete a source's tag; the record stays.
        ValueError: A source table could not be opened, or its tag could not be deleted; the record stays.
        ServiceUnavailableError: The catalog's database did not answer; the record stays.
    """
    if _held_by_another(database, location, uuid=uuid):
        log.warning("base_record_kept_for_another_holder", extra={"location": location, "ending": uuid})
        return False
    record = read_base_record(database, location)
    if record is None:
        return False
    clone_sources.release_all(clone_source_locations(record), clone_location=location, storage_options=storage_options)
    return database.write_blocking(partial(_forget, location=record.location))


def _held_by_another(database: Database, location: str, *, uuid: str | None) -> bool:
    held = database.read_blocking(partial(table_rows.at_path, location=location))
    return held is not None and held.uuid != uuid


def release_clone_sources(
    database: Database, location: str, *, uuid: str | None, storage_options: StorageOptions, record: BaseRecord | None = None
) -> list[str]:
    """Delete the tags a clone holds on its source tables, and return the sources a tag was deleted on.

    Call it before the clone's row ends. A tag is named for the clone's location, so when another table's row holds the
    location by now the tags are that table's, and none is deleted.

    Args:
        database: The catalog's database.
        location: Where the clone is.
        uuid: The clone, `None` for one that never had a row.
        storage_options: The options that reach the source tables.
        record: The clone's record, when the caller has read it already.

    Raises:
        OSError: The store did not answer a read or delete of a tag.
        ValueError: A source table could not be opened, or its tag could not be deleted.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if _held_by_another(database, location, uuid=uuid):
        log.warning("clone_source_tags_kept_for_another_holder", extra={"location": location, "ending": uuid})
        return []
    held = record if record is not None else read_base_record(database, location)
    return clone_sources.release_all(clone_source_locations(held), clone_location=location, storage_options=storage_options)


def clone_source_locations(record: BaseRecord | None) -> list[str]:
    """The root of each source table a clone reads through, once each; empty for a table that is no clone."""
    derived = [entry for entry in record.entries if entry.role is BaseRole.DERIVED_FROM] if record is not None else []
    return list(dict.fromkeys(key_uri(entry.store, entry.source_table or entry.path) for entry in derived))


def _standing_without_a_read(table_root: str, ref: BasePathRef, configured: Sequence[str]) -> BaseStanding | None:
    """The standing the path alone decides, or `None` when only the record can answer."""
    if not names_a_location(ref.path):
        # No entry can name it, since entries are validated locations.
        return BaseStanding.UNRECORDED
    if location_in_store(table_root, ref.path):
        return BaseStanding.OWN
    if not ref.is_dataset_root and any(location_in_store(base, ref.path) for base in configured):
        return BaseStanding.CONFIGURED
    return None


def is_own(table_root: str, ref: BasePathRef) -> bool:
    """Whether `ref` is a location inside the table's own root, in the same store."""
    return _standing_without_a_read(table_root, ref, ()) is BaseStanding.OWN


def _recorded(ref: BasePathRef, record: BaseRecord | None) -> RecordedBase | None:
    if record is None:
        return None
    path, store = normalise(ref.path), store_of(ref.path)
    return next((entry for entry in record.entries if (entry.path, entry.store, entry.is_dataset_root) == (path, store, ref.is_dataset_root)), None)


def judge_base(table_root: str, ref: BasePathRef, *, configured: Sequence[str], record: BaseRecord | None) -> BaseJudgement:
    """The standing of one base the table at `table_root` declares.

    Every comparison includes the store, so the same path under another scheme is another location. Whether a base is
    declared as a dataset root counts too, since data files are read through such a base: one inside a configured blob
    base is not covered by the configuration, and a recorded entry must agree on it.

    Args:
        table_root: The table's location.
        ref: The base as the manifest declares it.
        configured: The external blob bases the operator configured (`LANCE_EXTERNAL_BLOB_BASES`).
        record: The table's base record.
    """
    fast = _standing_without_a_read(table_root, ref, configured)
    if fast is not None:
        return BaseJudgement(ref=ref, standing=fast)
    entry = _recorded(ref, record)
    return BaseJudgement(ref=ref, standing=BaseStanding.RECORDED if entry else BaseStanding.UNRECORDED, entry=entry)


def judge_bases(
    table_root: str,
    refs: Sequence[BasePathRef],
    *,
    configured: Sequence[str],
    load_record: Callable[[], BaseRecord | None],
) -> list[BaseJudgement]:
    """`judge_base` for every declared base, calling `load_record` at most once and only when a base needs the record."""
    judgements: list[BaseJudgement] = []
    loaded = False
    record: BaseRecord | None = None
    for ref in refs:
        fast = _standing_without_a_read(table_root, ref, configured)
        if fast is not None:
            judgements.append(BaseJudgement(ref=ref, standing=fast))
            continue
        if not loaded:
            record, loaded = load_record(), True
        judgements.append(judge_base(table_root, ref, configured=configured, record=record))
    return judgements
