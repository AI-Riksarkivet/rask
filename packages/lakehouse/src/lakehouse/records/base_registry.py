"""The catalog's record of the foreign bases each table may declare: rows of ``rask.base_records`` and
``rask.base_entries`` in the catalog's database ([[LH-279]], ADR 0230 §1).

A MANIFEST'S BASE LIST IS A WRITER'S CLAIM. Any holder of a table's write vend can commit to it, and the
vend grants ``PutObject`` on ``<table>/*``, which covers ``_versions/`` — so ``add_bases`` lands an
``UpdateBases`` commit naming any path at all. Measured on pylance 12.0.0 (lh279 m2/m4/s4): a planted base
let the planting table read another table's rows through it, froze that table's compaction and deletion
as a "shallow-clone source", and was laundered as maintenance by the lineage reconcile. Every decision
that trusted the manifest's list was a decision a writer made.

THIS RECORD IS THE CATALOG'S WORD INSTEAD. It is written by the catalog's own create and register doors, on the catalog's
own database credential, which no vend reaches.

KEYED BY THE TABLE ROOT LOCATION, not the table's row. The consumers that judge a manifest (the vend, the blob door,
maintenance's pass and audit) hold a location; and a deregister ends the table's row while it leaves the bytes in place
with their record, so a clone registered there again reads the version it pins from the record once its own first
transaction has expired (lh279 s3). The key is the path the location decodes to (:func:`table_rows.claimed_path`), the
form a table's row keeps, so the catalog's percent-encoded spelling and the decoded directory discovery lists name one
record (lh279 r6 spellings). A table with no foreign base still has a record: it says the record was first written,
which the register door's allowlist gate reads.

ONE PREDICATE DECIDES A BASE'S STANDING for every consumer (:func:`judge_base`): inside the table's own
root, inside an operator-configured external blob base, or named by this record. A fourth answer —
unrecorded — is what the doors refuse and the pre-pass reports.

Every function taking a :class:`~lakehouse.database.Database` is BLOCKING (``read_blocking``, ``write_blocking``): callers
threadpool it, as a pass and a door's store work run.
"""

import logging
from collections.abc import Callable, Sequence
from enum import StrEnum
from functools import partial

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Text, delete, tuple_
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


class BaseRole(StrEnum):
    """What a recorded base is FOR, which decides what a consumer may do with it."""

    #: A pointer base for ``Blob.from_uri`` descriptors; readable, never a data-file base.
    EXTERNAL_BLOB = "external_blob"
    #: A base a fragment's ``base_id`` may resolve data files through (a multi-base create).
    DATA = "data"
    #: Another table's root this one reads through after its create (a clone, a pinned derivation).
    DERIVED_FROM = "derived_from"


class BaseOrigin(StrEnum):
    """Which catalog door wrote the entry."""

    CREATE = "create"
    REGISTER = "register"


class RecordedBase(BaseModel):
    """One base the catalog sanctioned for one table."""

    model_config = ConfigDict(frozen=True)

    #: The base location, normalised (:func:`lakehouse.lancekit.base_refs.normalise`).
    path: str
    #: The store the base resolves in (:func:`lakehouse.lancekit.base_refs.store_of`). The normalised
    #: ``path`` carries no scheme, and the same path under another scheme is another location. Read off
    #: ``path`` as spelled when none is given.
    store: str = ""
    role: BaseRole
    is_dataset_root: bool = False
    #: The manifest's alias for the base, carried for an operator; nothing decides on it.
    name: str | None = None
    origin: BaseOrigin
    #: The normalised root of the table this one derives from, for ``DERIVED_FROM``.
    source_table: str | None = None
    #: The source's tag that pins the relation, for a pinned ``DERIVED_FROM``.
    tag: str | None = None
    #: The source version a ``DERIVED_FROM`` entry's clone reads, and the source branch it is on (``None`` for main): what
    #: the clone's tag pins on ``source_table`` (:mod:`lakehouse.records.clone_sources`). Kept here because the clone's own first
    #: transaction, the only other place that says so, goes with the clone's own version expiry.
    version: int | None = None
    branch: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _the_store_its_spelling_names(cls, data: object) -> object:
        """``store`` read off ``path`` as spelled, before normalising drops the scheme, when none is given.

        A path that is neither a URI nor absolute names no store, and a guess would sanction the base in
        whichever store the guess picked — so it must come with its ``store``.
        """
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
        """What makes two entries the same base: where it is, what the manifest says it is, and what it is for.

        Not the ``origin`` or ``name``: a register that re-derives an entry a create already wrote is
        restating it, and counting it twice would make the record grow on every converge.
        """
        return self.path, self.store, self.is_dataset_root, self.role


class BaseRecordRow(SQLModel, table=True):
    """That the catalog wrote a record for the table at ``location``, shaped as revision 0016 creates it."""

    __tablename__ = "base_records"
    __table_args__ = ({"schema": SCHEMA},)

    #: Decoded, with no trailing slash, as a table's ``claimed_path``.
    location: str = SQLField(sa_column=Column(Text(collation="C"), primary_key=True))


class BaseEntryRow(SQLModel, table=True):
    """One base of one record, keyed by the record and the base's identity (:attr:`RecordedBase.identity`)."""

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
    tag: str | None = SQLField(default=None, sa_column=Column(Text, nullable=True))
    version: int | None = SQLField(default=None, sa_column=Column(BigInteger, nullable=True))
    branch: str | None = SQLField(default=None, sa_column=Column(Text, nullable=True))


class BaseRecord(BaseModel):
    """Every base the catalog sanctioned for the table rooted at ``location``."""

    #: The path the table's location decodes to (:func:`table_rows.claimed_path`).
    location: str
    #: ADD-ONLY for a live table: an entry leaves only when the write that added it failed.
    entries: list[RecordedBase] = Field(default_factory=list)


class BaseClaim(BaseModel):
    """What one :func:`claim_bases` call changed — exactly what :func:`release_claim` undoes."""

    #: The decoded path the record is keyed by.
    location: str
    #: This call created the record.
    created: bool
    #: Entries this call added, or re-pinned. All of them when ``created``.
    added: list[RecordedBase] = Field(default_factory=list)


class BaseStanding(StrEnum):
    """Why a declared base may be honoured — or that nothing says it may."""

    #: Inside the table's own root: its branches, a same-root clone. Needs no read.
    OWN = "own"
    #: Inside an operator-configured external blob base, declared as a plain (non-root) base: a pointer
    #: base, which no vend grants (the catalog serves its bytes). Needs no read.
    CONFIGURED = "configured"
    #: Named by the table's base record.
    RECORDED = "recorded"
    #: None of the above.
    UNRECORDED = "unrecorded"


class BaseJudgement(BaseModel):
    """The standing of one declared base, and the record entry that gave it, when one did."""

    ref: BasePathRef
    standing: BaseStanding
    entry: RecordedBase | None = None


def _entry(row: BaseEntryRow) -> RecordedBase:
    return RecordedBase.model_validate(row.model_dump(exclude={"location"}))


async def record_at(session: AsyncSession, location: str) -> BaseRecord | None:
    """The record for the table rooted at ``location``, in either spelling, or ``None`` when the catalog wrote none."""
    key = table_rows.claimed_path(location)
    if await session.get(BaseRecordRow, key) is None:
        return None
    found = await session.exec(select(BaseEntryRow).where(col(BaseEntryRow.location) == key).order_by(col(BaseEntryRow.path), col(BaseEntryRow.role)))
    return BaseRecord(location=key, entries=[_entry(row) for row in found.all()])


def read_base_record(database: Database, location: str) -> BaseRecord | None:
    """:func:`record_at`, from a thread.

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
    """Write the record for ``location`` when it is absent, insert each entry it lacks and re-pin one it holds at another
    version or branch; what changed.

    A clone registered again at a location reads the version its own first transaction names now, and the record is what
    a later registration tags from, so the entry is replaced whole. One held at its pin costs no write. Two claims on one
    location at once are put in order by the record's key and the entries' keys.
    """
    made = await session.exec(insert(BaseRecordRow).values(location=location).on_conflict_do_nothing().returning(col(BaseRecordRow.location)))
    created = made.first() is not None
    if not entries:
        return BaseClaim(location=location, created=created)
    statement = insert(BaseEntryRow).values([{"location": location, **entry.model_dump(mode="json")} for entry in entries])
    excluded = statement.excluded
    statement = statement.on_conflict_do_update(
        index_elements=["location", "path", "store", "is_dataset_root", "role"],
        set_={column: excluded[column] for column in ("name", "origin", "source_table", "tag", "version", "branch")},
        where=tuple_(col(BaseEntryRow.version), col(BaseEntryRow.branch)).is_distinct_from(tuple_(excluded.version, excluded.branch)),
    ).returning(col(BaseEntryRow.path), col(BaseEntryRow.store), col(BaseEntryRow.is_dataset_root), col(BaseEntryRow.role))
    changed = {(path, store, is_root, BaseRole(role)) for path, store, is_root, role in (await session.exec(statement)).all()}
    return BaseClaim(location=location, created=created, added=[entry for entry in entries if entry.identity in changed])


def claim_bases(database: Database, location: str, entries: Sequence[RecordedBase]) -> BaseClaim:
    """Ensure every entry is in the record for ``location``; return what this call changed.

    Writes the record when it is absent — an EMPTY entry list included, so a table with no foreign base still has a
    record — and adds the entries it lacks, in one transaction. An entry already present (same
    :attr:`RecordedBase.identity`) at its pin costs no write.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; nothing was claimed.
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
    """Undo one :func:`claim_bases` whose write never landed: delete the record it created, or remove the entries it added.

    A record this claim created is deleted outright even if a concurrent claim merged into it since. That direction is
    fail-closed: the merged table's base becomes unrecorded, which the doors refuse, rather than a record outliving the
    write it sanctioned and vouching for a base no manifest names. An entry it re-pinned is removed rather than put back
    at its old pin, for the same reason.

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
    """Remove the whole record of the table ``uuid`` at ``location``, whose bytes are gone; ``False`` when there was none.

    The one removal that is not a claim's undo: a record outliving the manifest it describes would sanction those bases
    for whatever is next written at the location.

    THE CLONE TAGS GO FIRST. Each ``derived_from`` entry names a source whose version a tag keeps for this clone
    (:mod:`lakehouse.records.clone_sources`, ADR 0198); the record is the one place that still lists them, so they are
    released before it is deleted, and a failure leaves the record for the retry. The table's data directories are held
    by rows that end with the table's own (:mod:`lakehouse.records.table_rows`).

    The record is keyed by the location, so while another table's row holds the location the record is that table's: an
    end of this table landing after a registration there forgets nothing and answers ``False``, as it keeps that table's
    tags (:func:`release_clone_sources`). Judged by the uuid, never by the name, which a table registered there under the
    same name shares ([[LH-575]]); ``None`` for a table no row identifies ([[LH-534]]).

    Raises:
        OSError: The store refused a source's tag read or delete; the record stands.
        ValueError: A source's dataset stands and could not be opened, or its tag could not be deleted; the record stands.
        ServiceUnavailableError: The catalog's database did not answer; the record stands.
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
    """Delete the tag the clone ``uuid`` at ``location`` holds on each source its record names as ``derived_from``; the
    sources a tag was deleted on (ADR 0198 §1). ``record`` is the clone's, when the caller already read it. ``uuid`` is
    ``None`` for a clone no row identifies, which only the estate admin's deregister reaches ([[LH-534]]).

    Every door that stops governing a clone asks it, before the clone's row ends: one that forgets the record
    (:func:`forget_base_record`), and a deregister, which keeps the record for the bytes it leaves in place and ends what
    the catalog promised them. A tag is named for its clone's location (:func:`clone_sources.tag_of`), so a clone
    registered there since holds a tag of the same name: while another table's row holds the location, the tags are
    that table's, and none is deleted.

    Raises:
        OSError: The store did not answer a source's tag read or delete.
        ValueError: A source's dataset stands and could not be opened, or its tag could not be deleted.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if _held_by_another(database, location, uuid=uuid):
        log.warning("clone_source_tags_kept_for_another_holder", extra={"location": location, "ending": uuid})
        return []
    held = record if record is not None else read_base_record(database, location)
    return clone_sources.release_all(clone_source_locations(held), clone_location=location, storage_options=storage_options)


def clone_source_locations(record: BaseRecord | None) -> list[str]:
    """The root of each source table the clone ``record`` describes reads through (its ``derived_from`` entries), where
    the clone's tags stand (:mod:`lakehouse.records.clone_sources`); empty for a table that is no clone.

    One source per table: a clone of a branch also records the branch's directory, which lies inside its table's root.
    """
    derived = [entry for entry in record.entries if entry.role is BaseRole.DERIVED_FROM] if record is not None else []
    return list(dict.fromkeys(key_uri(entry.store, entry.source_table or entry.path) for entry in derived))


def _standing_without_a_read(table_root: str, ref: BasePathRef, configured: Sequence[str]) -> BaseStanding | None:
    """OWN or CONFIGURED when the path alone says so; UNRECORDED when no record could; ``None`` when only the record can answer."""
    if not names_a_location(ref.path):
        # No record entry can name it (entries are validated locations), so no read is spent on it.
        return BaseStanding.UNRECORDED
    if location_in_store(table_root, ref.path):
        return BaseStanding.OWN
    if not ref.is_dataset_root and any(location_in_store(base, ref.path) for base in configured):
        return BaseStanding.CONFIGURED
    return None


def is_own(table_root: str, ref: BasePathRef) -> bool:
    """Whether the table rooted at ``table_root`` owns ``ref``: a location inside its root, in its store."""
    return _standing_without_a_read(table_root, ref, ()) is BaseStanding.OWN


def _recorded(ref: BasePathRef, record: BaseRecord | None) -> RecordedBase | None:
    if record is None:
        return None
    path, store = normalise(ref.path), store_of(ref.path)
    return next((entry for entry in record.entries if (entry.path, entry.store, entry.is_dataset_root) == (path, store, ref.is_dataset_root)), None)


def judge_base(table_root: str, ref: BasePathRef, *, configured: Sequence[str], record: BaseRecord | None) -> BaseJudgement:
    """The standing of one base the table rooted at ``table_root`` declares.

    ``configured`` is the operator's external-blob base list (``LANCE_EXTERNAL_BLOB_BASES``). A base
    inside one counts only when it is declared as a plain base: a configured base declared as a DATASET
    ROOT resolves data files through it, which no configuration sanctioned. A recorded entry matches on
    its normalised path AND its root-ness, for the same reason. Every one of the three compares the store
    as well as the path (:func:`lakehouse.lancekit.base_refs.store_of`): the table's own path, a
    configured base or a recorded one spelled under another scheme is another location.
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
    """:func:`judge_base` over every declared base, reading the record at most once and only when a base needs it.

    The zero-IO path answers every base inside the table's own root and every configured one, which is
    what the live estate declares (lh279 inventory: 732 of 735 non-self edges on one sweep tick), so
    the common table costs no record read at all.
    """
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
