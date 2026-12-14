"""Find every committed version the catalog has no record of announcing: the commit is the outbox ([[LH-497]]).

The catalog announces a write after its commit, by writing the event as a row it owes the bus and publishing it (ADR
0230 §7), and a crash between the commit and the row loses the announcement. The version itself is not lost: the catalog recorded the
caller it authorized every commit for (:mod:`catalog.services.commit_rows`, ADR 0187), a catalog door's commit
names its lineage operation (``rask.operation``), and an announcement's run id is derived from the commit itself
(:mod:`catalog.core.commit_ids`). So each table's own version log is the outbox: a pass reads each ref's versions after
its mark, looks for each among the commits the catalog recorded announcing, and hands the caller every version it holds
no record of, rebuilt from the version log and
signed for the author recorded, never for the ``rask.author`` a version carries, which any writer that can put a final
manifest can stamp. A version the catalog recorded no author for was committed past every door, and is counted.

ANNOUNCED means a row of ``rask.provenance`` keyed by the table's uuid, the ref and its incarnation, and the version
(ADR 0231): name-independent, so a table renamed since its write is not announced again under its new name. The catalog
writes that row in the transaction that owes the commit's event (`catalog.services.owed_publisher.OwedPublisher`), so a
commit has both or neither; the path that publishes an event with no row by design writes it too, and so does this
pass's own re-announcement. One query a table reads the rows recorded inside the pass's window
(:class:`RecordedCommits`), so the pass reads no Lance table but the one it judges, and needs no service but the
catalog's own database. A version it looks for and that window does not hold is then looked up by its key, every such
version of a ref in one statement, since a row's time and a manifest's are two clocks: a store restored beside its
database stamps every manifest at the restore while each row keeps the time it was recorded, so a version the store
calls young can have a row older than the window, and it was announced all the same. A commit whose event went out
with no row (the database failed right after the commit) has no provenance row either, so it is announced again; the
stream then holds its event twice under one id where the first publish is outside the duplicate window, which a
follower that already sees at-least-once delivery identifies by its id.

A version is looked for only once it is older than the grace (``LANCE_COMMIT_RECONCILE_GRACE_SECONDS``): the inline
publish and the relay of events owed deliver a commit's own announcement well within it, and an announcement of one
still owed is that row, under the one event id the derived run id gives both, so it goes out once either way.

A REGISTERED table is looked at only after its register ([[LH-550]]). The versions a register attaches were committed
past every door, so the catalog announced none of them and vouches for no ``rask.author`` they carry; the register's own
``register_table`` marker is their announcement. The register door marks each ref at the head it found
(:func:`registered_heads`) in the transaction of the table's claim, which makes it one a pass reads.

Every function is BLOCKING IO; callers threadpool it.
"""

import logging
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Final
from uuid import UUID

import lance
from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import lineage_emit, run_context, table_objects
from catalog.core.config import Settings
from catalog.services import commit_rows, maintenance_commits, managed_versions, provenance
from catalog.services.tables import commits, versions
from lakehouse.database import Database
from lakehouse.lancekit import auto_cleanup
from lakehouse.lancekit.base_refs import decoded_path, key_uri, store_of
from lakehouse.lancekit.features import flags_from_open_error
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.lancekit.manifest_names import committed_version
from lakehouse.problems.outage import store_refusal
from lakehouse.records.governed_objects import hold_standing
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions, on_s3


log = logging.getLogger(__name__)

#: Lance operations a version can carry that no door announces: a branch's first version (Lance's own ``create_branch``
#: commits a ``Clone``). A disarm of commit-path cleanup is the other version no door announces (:func:`_only_disarms`).
_UNANNOUNCED: Final = frozenset({"Clone"})
#: The operations a door stamps on a commit nothing announces: the pass asks for its recorded author, as for
#: any door's commit (ADR 0187), and announces none ([[LH-575]]).
_AUTHORED_UNANNOUNCED: Final = frozenset({maintenance_commits.RAISE_LISTING_FLOOR})


class Commit(BaseModel):
    """One committed version the catalog holds no record of announcing, as its version log records it."""

    model_config = ConfigDict(frozen=True)

    version: int
    branch: str | None
    branch_identifier: str | None
    operation: str
    #: The author the catalog recorded authorizing it (ADR 0187); ``None`` where it recorded nobody: a commit made past
    #: every door, or one where the catalog authenticates nobody.
    author: str | None = None
    #: The commit's ``rask.*`` run, when it names one.
    run: run_context.RunContext | None
    #: The trace of the request whose door made the commit (``rask.traceparent``), which its announcement is made in;
    #: ``None`` for a commit that names none (a stock client's), announced in the reconcile's own trace.
    traceparent: str | None = None
    committed_at: str | None
    #: Whether a table's first version committed rows, which makes its create a write ([[LH-492]]).
    commits_rows: bool
    transaction_uuid: str


class RefScan(BaseModel):
    """What a pass found on one ref of one table."""

    model_config = ConfigDict(frozen=True)

    branch: str | None
    branch_identifier: str | None
    #: The versions to announce, oldest first.
    missing: tuple[Commit, ...] = ()
    #: Versions of an operation a door commits for which the catalog recorded no author: committed past every door, so
    #: unannounceable.
    unauthored: tuple[int, ...] = ()
    #: The commits whose recorded author is no longer needed: their versions are announced, past the horizon, or counted
    #: unauthored.
    forget: tuple[Commit, ...] = ()
    #: The highest version up to which every version is announced, unannounced by design, or unauthored.
    mark: int | None = None


class RecordedCommits:
    """The commits of one table the catalog recorded inside a pass's window (`catalog.services.provenance.recorded_since`):
    read on the first ask and kept for the pass, so a table with no version to look for costs no read of the database.

    A row of ``rask.provenance`` is written only by the catalog, in the transaction that owes a commit's event (a door's,
    or the reconcile's own re-announcement), and by the path that publishes an event with no row by design. A version
    with a row was announced, whatever the bus did with it since: a row whose event was refused is the refused events
    door's and its alert's, never a version to announce again every pass.

    Args:
        database: The catalog's database, read from the pass's own thread (`lakehouse.database.Database.read_blocking`).
        table_uuid: The table whose commits are read.
        since: The oldest ``recorded_at`` read.
    """

    def __init__(self, database: Database, table_uuid: str, *, since: datetime) -> None:
        self._database = database
        self._table = UUID(table_uuid)
        self._since = since
        self._recorded: frozenset[tuple[str, int]] | None = None

    def holds(self, ref: str, version: int) -> bool:
        """Whether the catalog recorded the commit of ``version`` on ``ref`` (:func:`commit_rows.ref_key`'s key).

        Raises:
            ServiceUnavailableError: The database did not answer: the pass decides nothing for this table.
            InternalError: The database refused the read.
        """
        if self._recorded is None:
            self._recorded = self._database.read_blocking(partial(_recorded, table=self._table, since=self._since))
        return (ref, version) in self._recorded

    def among(self, branch: str | None, branch_identifier: str | None, versions: Sequence[int]) -> frozenset[int]:
        """Which of ``versions`` of the ref the catalog recorded, whenever it recorded them.

        The window's rows answer first, and only a version they do not hold is looked up by its key, all of a ref's in
        one statement: a version the store stamped young can have a row recorded long before, once the store was
        restored (its objects stamped at the restore) beside a database that kept each row's own time.

        Raises:
            ServiceUnavailableError: The database did not answer: the pass decides nothing for this table.
            InternalError: The database refused the read.
        """
        key = commit_rows.ref_key(branch, branch_identifier)
        held = frozenset(version for version in versions if self.holds(key, version))
        rest = [version for version in versions if version not in held]
        if not rest:
            return held
        found = self._database.read_blocking(partial(_recorded_among, table=self._table, branch=branch, branch_identifier=branch_identifier, versions=rest))
        return held | found


async def _recorded(session: AsyncSession, *, table: UUID, since: datetime) -> frozenset[tuple[str, int]]:
    return await provenance.recorded_since(session, table, since=since)


async def _recorded_among(session: AsyncSession, *, table: UUID, branch: str | None, branch_identifier: str | None, versions: Sequence[int]) -> frozenset[int]:
    return await provenance.recorded_among(session, table, branch=branch, branch_identifier=branch_identifier, versions=versions)


def _listed_refs(dataset: lance.LanceDataset) -> list[tuple[str | None, str | None]]:
    """Main, then each branch ``dataset`` lists, with the incarnation the same listing records: the one key a pass and a
    register's marks both read a ref by."""
    listed = dataset.branches.list() or {}
    return [(None, None), *((name, versions.identifier_of(listed[name])) for name in sorted(listed))]


def registered_heads(location: str, so: StorageOptions) -> dict[str, int]:
    """Each ref's head version of the dataset at ``location``, keyed as :func:`reconcile_table` keys a mark, main and each
    branch by its incarnation: a register marks each there, so a pass looks only for the commits made after the register
    that attaches it ([[LH-550]]). A location holding no committed version has no head to mark, and a pass finds nothing
    there until a commit lands.

    Raises:
        ServiceUnavailableError: The store did not answer a read of a ref's head.
        InternalError: A ref's head could not be read for any other reason.
    """
    try:
        return _heads_of(location, so)
    except (OSError, ValueError) as exc:
        log.warning("registered_heads_unmarked", extra={"location": location, "error": str(exc)[:300]})
        raise store_refusal(exc, reading=f"marking the heads of the dataset at {location!r}", so="it was not registered") from exc


def _heads_of(location: str, so: StorageOptions) -> dict[str, int]:
    """Each ref's head version, keyed as a mark keys it.

    None when the location holds no committed version, or when pylance refuses to open the dataset over its feature
    flags: the register's judge refuses such a dataset, 400 for mixed data file versions and 503 for any other flag
    (`table_bases.judge_registered_table`).
    """
    if not table_objects.holds_a_version(location, so):
        return {}
    try:
        dataset = open_dataset(location, storage_options=so.in_clear() or None, session=fresh_session())
    except (OSError, ValueError) as exc:
        if flags_from_open_error(exc) is not None:
            return {}
        raise
    return {
        commit_rows.ref_key(branch, identifier): (dataset if branch is None else dataset.checkout_version((branch, None))).version
        for branch, identifier in _listed_refs(dataset)
    }


class ReconcileReadError(Exception):
    """A ref's version log could not be read past a point: the pass stops there and keeps the mark it had."""


def scan_ref(
    location: str,
    so: StorageOptions,
    *,
    root: lance.LanceDataset,
    branch: str | None,
    branch_identifier: str | None,
    mark: int | None,
    announced: Callable[[str | None, str | None, Sequence[int]], frozenset[int]],
    horizon: timedelta,
    grace: timedelta,
    record_of: Callable[[str, int, str], commit_rows.CommitAuthor | None],
    authenticates: bool,
) -> RefScan:
    """Every version of ``branch`` after ``mark``, older than ``grace`` and younger than ``horizon``, that the catalog
    holds no record of announcing (``announced``, asked the ref and every such version at once, and answering those it
    recorded). ``root`` is the table at ``location``, opened; ``announced`` is asked only when a version has to be looked
    for, so a ref with nothing after its mark costs no read of the records. A version's record is its row, whenever it
    was written: a store restored beside its database stamps every manifest at the restore, so a version the store calls
    young may have a row recorded long before.

    A VERSION'S AGE IS THE STORE'S (ADR 0179): the time the store stamped on its ``_versions/`` manifest
    (``LastModified``) against the store's own clock at one listing of the ref's ``_versions/``, the listing
    ``ListTableVersions`` itself reads (``lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md`` §
    ListTableVersions). Never the manifest's own ``timestamp``, which its writer wrote on its own clock: a writer whose
    clock ran a day behind made each of its versions read as past the horizon, confirmed unread and never announced.

    A MARK ABOVE ITS REF'S HEAD IS DROPPED: one standing above the highest version the listing holds was never confirmed
    against these versions, so the pass reads the ref again from its start within the horizon, as for a ref with no
    mark; a lower mark costs a re-read, never a skipped version. Clamping it to the head instead would confirm a head no
    pass judged. A supported restore (#907) puts the store and the database back to one point together, so no mark
    stands above a head; one does only where a store was restored alone, and there the version numbers the restore
    reused are still matched to the provenance of the commits that first held them
    (:func:`catalog.services.provenance.recorded_among` matches by version number), which dropping the mark does not
    undo.

    A version announced is confirmed, whoever made it. The horizon lies inside the commit topic's retention: a version
    older is past it, so no follower could read its announcement now, and the pass confirms it unread. ``record_of`` answers,
    for a transaction's uuid, the version it holds and the ref's key, the record of the author the catalog authorized that
    commit there for, the only author a re-announcement is signed for (ADR 0187), and only when the version holds the
    manifest the record names, if it names one: a version's own ``rask.author`` is whatever its writer stamped, and its
    transaction's uuid is one every reader of the table sees. ``authenticates`` is whether the
    catalog authenticates its callers: where it does, a missing version the catalog recorded no author for was committed
    past every door, and is counted rather than announced, since an announcement must name who made it; so is a version
    whose transaction cannot be read, or whose operation no door commits. A version of an operation a door stamps and nothing announces (:data:`_AUTHORED_UNANNOUNCED`, a floor
    raise) is confirmed once its author is recorded, and counted otherwise, never announced.

    Raises:
        ReconcileReadError: The ref's ``_versions/`` could not be listed, or a retained version could not be read or is
            not in that listing; the mark stops before it.
        OSError: The manifest a recorded author names could not be read.
        ServiceUnavailableError: The catalog's database did not answer a read of a recorded author.
    """
    key = commit_rows.ref_key(branch, branch_identifier)
    ref_location = managed_versions.CommitRef(table_location=location, branch=branch).location
    stamped, at = _stamped_versions(ref_location, so)
    mark = _none_above_the_head(mark, stamped)
    if branch is None and mark is not None and stamped and max(stamped) <= mark:
        # Main's own listing holds no manifest after the mark, so the ref's version log is not read for one.
        return RefScan(branch=branch, branch_identifier=branch_identifier, mark=mark)
    after, before = at - horizon, at - grace
    looked_for = sorted(version for version, when in stamped.items() if (mark is None or version > mark) and after <= when < before)
    recorded = announced(branch, branch_identifier, looked_for) if looked_for else frozenset()
    missing: list[Commit] = []
    unauthored: list[int] = []
    forget: list[Commit] = []
    confirmed = mark
    contiguous = True
    reading = _RefReading(
        location=location,
        so=so,
        branch=branch,
        branch_identifier=branch_identifier,
        key=key,
        ref_location=ref_location,
        after=after,
        recorded=recorded,
        record_of=record_of,
        authenticates=authenticates,
    )
    for version, handle in _versions_after(root, location, branch, mark=mark):
        when = stamped.get(version)
        if when is None:
            raise ReconcileReadError(f"version {version} of {location} on {branch or 'main'} has no manifest the store lists")
        if when >= before:
            break
        found = _judge_version(reading, handle, version, when=when)
        if found.unauthored:
            unauthored.append(version)
        if found.forget is not None:
            forget.append(found.forget)
        if found.missing is not None:
            missing.append(found.missing)
            contiguous = False
        if contiguous:
            confirmed = version
    return RefScan(
        branch=branch,
        branch_identifier=branch_identifier,
        missing=tuple(missing),
        unauthored=tuple(unauthored),
        forget=tuple(forget),
        mark=confirmed,
    )


def _none_above_the_head(mark: int | None, stamped: dict[int, datetime]) -> int | None:
    """``mark``, or ``None`` where it stands above the highest version the ref's listing holds."""
    if mark is None or not stamped or mark <= max(stamped):
        return mark
    return None


class _RefReading(BaseModel):
    """What :func:`scan_ref` judges every retained version of one ref by, read once per pass."""

    model_config = ConfigDict(frozen=True)

    location: str
    so: StorageOptions
    branch: str | None
    branch_identifier: str | None
    key: str
    ref_location: str
    after: datetime
    # The versions the pass looks for whose commit the catalog recorded, read once for the ref.
    recorded: frozenset[int]
    record_of: Callable[[str, int, str], commit_rows.CommitAuthor | None]
    authenticates: bool


class _VersionFinding(BaseModel):
    """What one version is to a pass: counted unauthored, an author record to forget, a version to announce."""

    model_config = ConfigDict(frozen=True)

    unauthored: bool = False
    forget: Commit | None = None
    missing: Commit | None = None


def _judge_version(reading: _RefReading, handle: lance.LanceDataset, version: int, *, when: datetime) -> _VersionFinding:
    """What :func:`scan_ref` makes of ``version``, read through ``handle`` and stamped ``when``, by the rules it states."""
    announced = when < reading.after or version in reading.recorded
    try:
        commit = _commit_at(handle, version, branch=reading.branch, branch_identifier=reading.branch_identifier)
    except UnidentifiedCommitError as exc:
        if not announced and reading.authenticates:
            log.warning("commit_reconcile_unidentified", extra={"location": reading.location, "branch": reading.branch, "version": version, "error": str(exc)})
            return _VersionFinding(unauthored=True)
        commit = None
    if commit is None:
        return _VersionFinding()
    if commit.operation in _AUTHORED_UNANNOUNCED:
        if when < reading.after:
            # Past the horizon, as every other version: its author is judged only while a follower could still be told.
            return _VersionFinding(forget=commit)
        record = reading.record_of(commit.transaction_uuid, version, reading.key)
        counted = _signed_for(record, reading.ref_location, reading.so, version=version) is None and reading.authenticates
        return _VersionFinding(unauthored=counted, forget=commit if record is not None else None)
    if announced:
        return _VersionFinding(forget=commit)
    record = reading.record_of(commit.transaction_uuid, version, reading.key)
    author = _signed_for(record, reading.ref_location, reading.so, version=version)
    if author is None and reading.authenticates:
        # This ref's record for other bytes signs nothing, and is not needed once the version is counted.
        return _VersionFinding(unauthored=True, forget=commit if record is not None else None)
    return _VersionFinding(missing=commit.model_copy(update={"author": author}))


def _signed_for(record: commit_rows.CommitAuthor | None, ref_location: str, so: StorageOptions, *, version: int) -> str | None:
    """The author a re-announcement of ``version`` is signed for: the one ``record`` names, when the record was read off the
    landed version or names the manifest committed there; ``None`` otherwise, a version put past every door under another
    commit's transaction uuid included.

    Raises:
        OSError: The manifest committed as ``version`` could not be read.
    """
    if record is None:
        return None
    if record.manifest is not None and record.manifest != commits.committed_manifest_digest(ref_location, so, version):
        return None
    return record.author


def _versions_after(root: lance.LanceDataset, location: str, branch: str | None, *, mark: int | None) -> Iterator[tuple[int, lance.LanceDataset]]:
    """Each retained version of ``branch`` of the table ``root`` (at ``location``) after ``mark``, oldest first, opened.

    The retained versions are the ref's own listing: a version cleanup reclaimed is not in it, so it is skipped, and a
    retained version that fails to open stops the pass rather than being taken for reclaimed.

    Raises:
        ReconcileReadError: A retained version could not be opened.
    """
    latest = root.checkout_version((branch, None)) if branch is not None else root
    retained = sorted(int(entry["version"]) for entry in latest.versions())
    for version in (v for v in retained if mark is None or v > mark):
        try:
            handle = latest.checkout_version((branch, version) if branch is not None else version)
        except (OSError, ValueError) as exc:
            raise ReconcileReadError(f"retained version {version} of {location} on {branch or 'main'} could not be opened: {exc}") from exc
        yield version, handle


def _stamped_versions(ref_location: str, so: StorageOptions) -> tuple[dict[int, datetime], datetime]:
    """When the store stamped each committed manifest of the ref at ``ref_location`` (its ``LastModified``), by version, and
    the store's clock at that one listing of the ref's ``_versions/``. A version found under both naming schemes is stamped
    at the later of the two, so it is looked for no earlier than either says.

    Raises:
        ReconcileReadError: The store refused, or could not be reached for, the listing.
    """
    versions = f"{key_uri(store_of(ref_location), decoded_path(ref_location))}/_versions" if on_s3(ref_location) else f"{ref_location.rstrip('/')}/_versions"
    try:
        listing = stored_objects.list_under_at(versions, so)
    except OSError as exc:
        raise ReconcileReadError(f"the versions of {ref_location} could not be listed: {exc}") from exc
    stamped: dict[int, datetime] = {}
    for listed in listing.objects:
        if (version := committed_version(listed.path)) is not None:
            stamped[version] = max(stamped.get(version, listed.modified), listed.modified)
    return stamped, listing.at


class UnidentifiedCommitError(Exception):
    """A version whose transaction cannot be read, or names an operation no door commits: none of the catalog's."""


def _commit_at(handle: lance.LanceDataset, version: int, *, branch: str | None, branch_identifier: str | None) -> Commit | None:
    """The commit at ``version`` as the doors announce it, or ``None`` for one no door announces.

    Raises:
        UnidentifiedCommitError: The version names no transaction, or one whose operation no door commits.
    """
    transaction = handle.read_transaction(version)
    if transaction is None:
        raise UnidentifiedCommitError(f"version {version} names no transaction")
    properties = dict(transaction.transaction_properties or {})
    name = type(transaction.operation).__name__
    if name in _UNANNOUNCED or _only_disarms(transaction.operation):
        return None
    operation = properties.get(run_context.OPERATION_PROPERTY) or _operation_of(name, version=version, branch=branch)
    if operation is None:
        raise UnidentifiedCommitError(f"version {version} commits a {name}, which no door commits")
    stock = {key: value for key, value in properties.items() if key not in run_context.DOOR_PROPERTIES}
    try:
        run = run_context.from_properties(stock)
    except InvalidInputError:
        # A malformed run is announced without one, never dropped.
        run = None
    fragments = getattr(transaction.operation, "fragments", None) or []
    return Commit(
        version=version,
        branch=branch,
        branch_identifier=branch_identifier,
        operation=operation,
        run=run,
        traceparent=properties.get(run_context.TRACEPARENT_PROPERTY),
        committed_at=versions.commit_time(handle),
        commits_rows=operation == lineage_emit.CREATE_TABLE and sum(int(fragment.physical_rows or 0) for fragment in fragments) > 0,
        transaction_uuid=transaction.uuid,
    )


def _operation_of(name: str, *, version: int, branch: str | None) -> str | None:
    """The lineage operation ``version/create`` announces a stock commit of Lance operation ``name`` as."""
    if branch is None and version == 1:
        return lineage_emit.CREATE_TABLE
    if name == lance.LanceOperation.BaseOperation.__name__:
        # The one operation pylance models no class for that `version/create` admits ([[LH-471]]).
        return lineage_emit.COMPACT_TABLE
    return managed_versions.LINEAGE_OPERATION.get(name)


def _only_disarms(operation: object) -> bool:
    """Whether a version disarms commit-path cleanup and does nothing else: an ``UpdateConfig`` removing
    ``lance.auto_cleanup.*`` keys alone (:func:`lakehouse.lancekit.auto_cleanup.disarm`), which every door commits before its own
    and nothing announces ([[LH-245]]). It deletes nothing and reaches no row, so it needs no author. Any other config
    commit is a door's, its author recorded, or was made past every door ([[LH-575]]). Measured on pylance 13.0.0:
    ``delete_config_keys`` records each key in ``config_updates`` mapped to ``None``, ``replace`` false, and the other three
    maps empty."""
    if type(operation).__name__ != "UpdateConfig":
        return False
    if any(getattr(operation, field, None) for field in ("table_metadata_updates", "schema_metadata_updates", "field_metadata_updates")):
        return False
    config = getattr(operation, "config_updates", None)
    updates = getattr(config, "updates", None)
    if not updates or getattr(config, "replace", False):
        return False
    return all(value is None and str(key).startswith(auto_cleanup.AUTO_CLEANUP_PREFIX) for key, value in dict(updates).items())


class TableReconcile(BaseModel):
    """What a pass found on one table: each ref it read, and what it could not read."""

    model_config = ConfigDict(frozen=True)

    scans: tuple[RefScan, ...] = ()
    unreadable: tuple[str, ...] = ()


#: How much earlier than the horizon the recorded commits are read: a row is recorded after its commit, never before, but
#: the database's clock, the store's and the catalog's may disagree.
_CLOCK_SLACK: Final = timedelta(minutes=10)


def recorded_commits(settings: Settings, database: Database, *, table_uuid: str, now: datetime) -> RecordedCommits:
    """What a pass at ``now`` judges ``table_uuid``'s versions announced by: its commits the catalog recorded back to the
    horizon (``LANCE_COMMIT_RECONCILE_HORIZON_SECONDS``) and a slack before it."""
    since = now - timedelta(seconds=settings.commit_reconcile_horizon_seconds) - _CLOCK_SLACK
    return RecordedCommits(database, table_uuid, since=since)


def reconcile_table(
    settings: Settings,
    so: StorageOptions,
    *,
    segments: list[str],
    location: str,
    table_uuid: str,
    recorded: RecordedCommits,
    database: Database,
) -> TableReconcile:
    """Scan every ref of the table at ``location`` against the commits the catalog ``recorded`` announcing; then, in one
    transaction of ``database``, forget the recorded author of every commit the scan confirmed and keep each mark it
    confirmed: a mark raised, or one that stood above its ref's head lowered to what the re-read confirmed, or dropped
    where it confirmed nothing.

    The window is the grace (``LANCE_COMMIT_RECONCILE_GRACE_SECONDS``) at the young end and the horizon
    (``LANCE_COMMIT_RECONCILE_HORIZON_SECONDS``, inside the commit topic's retention) at the old end. A ref whose log cannot be
    read keeps the mark it had and is named in ``unreadable``. A table only declared has no ref to read.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer; no author was forgotten and no mark moved.
    """
    if not table_objects.holds_a_version(location, so):
        # A table only declared holds no version, so nothing of it was announced or lost.
        return TableReconcile()
    marks = database.read_blocking(partial(commit_rows.read_marks, table_uuid=table_uuid))
    root = open_dataset(location, storage_options=so.in_clear() or None, session=fresh_session())
    scans: list[RefScan] = []
    unreadable: list[str] = []
    for branch, identifier in _listed_refs(root):
        try:
            scans.append(
                scan_ref(
                    location,
                    so,
                    root=root,
                    branch=branch,
                    branch_identifier=identifier,
                    mark=marks.refs.get(commit_rows.ref_key(branch, identifier)),
                    announced=recorded.among,
                    horizon=timedelta(seconds=settings.commit_reconcile_horizon_seconds),
                    grace=timedelta(seconds=settings.commit_reconcile_grace_seconds),
                    record_of=lambda transaction_uuid, version, ref: database.read_blocking(
                        partial(commit_rows.recorded, table_uuid=table_uuid, transaction_uuid=transaction_uuid, version=version, ref=ref)
                    ),
                    authenticates=settings.oidc_enabled,
                )
            )
        except ReconcileReadError as exc:
            log.error("commit_reconcile_ref_unreadable", extra={"table": segments, "branch": branch, "error": str(exc)[:300]})
            unreadable.append(commit_rows.ref_key(branch, identifier))
    raised: dict[str, int] = {}
    lowered: dict[str, int | None] = {}
    for scan in scans:
        key = commit_rows.ref_key(scan.branch, scan.branch_identifier)
        held = marks.refs.get(key)
        if scan.mark is None:
            if held is not None:
                lowered[key] = None
        elif held is None or scan.mark > held:
            raised[key] = scan.mark
        elif scan.mark < held:
            lowered[key] = scan.mark
    forgotten = [(commit.transaction_uuid, commit.version) for scan in scans for commit in scan.forget]
    if raised or lowered or forgotten:
        database.write_blocking(partial(_keep, table_uuid=table_uuid, forgotten=forgotten, raised=raised, lowered=lowered))
    return TableReconcile(scans=tuple(scans), unreadable=tuple(unreadable))


async def _keep(session: AsyncSession, *, table_uuid: str, forgotten: list[tuple[str, int]], raised: dict[str, int], lowered: dict[str, int | None]) -> None:
    """Forget the authors of the ``forgotten`` commits and move the table's marks, in one transaction: a mark moves only with
    the authors of the versions it confirmed. Nothing for a table whose row is gone, whose rows went with it."""
    if not await hold_standing(session, UUID(table_uuid)):
        return
    await commit_rows.forget_authors(session, table_uuid, forgotten)
    await commit_rows.raise_marks(session, table_uuid, raised)
    await commit_rows.lower_marks(session, table_uuid, lowered)
