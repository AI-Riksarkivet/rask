"""Find the committed versions of a table that the catalog never announced.

A version counts as announced when `rask.provenance` has a row for it (ADR 0231). A pass reads each branch's versions
after the mark it left last time, and rebuilds an unannounced one from the version log and the author the catalog
recorded. The `rask.author` a version itself carries is never used, because any writer can stamp it.

Every function blocks, so call it from a thread.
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
from catalog.services import commit_rows, managed_versions, provenance
from catalog.services.tables import commits, versions
from lakehouse.database import Database
from lakehouse.lancekit import auto_cleanup
from lakehouse.lancekit.features import flags_from_open_error
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.lancekit.manifest_names import committed_version
from lakehouse.problems.outage import store_refusal
from lakehouse.records.governed_objects import hold_standing
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

#: Lance operations that are not announced: `create_branch` commits a branch's first version as a `Clone`.
_UNANNOUNCED: Final = frozenset({"Clone"})


class Commit(BaseModel):
    """One committed version, as the table's version log records it."""

    model_config = ConfigDict(frozen=True)

    version: int
    branch: str | None
    branch_identifier: str | None
    operation: str
    #: The author the catalog recorded, or `None` when it recorded none.
    author: str | None = None
    #: The person the author's request named as the one it acted for.
    originator: str | None = None
    run: run_context.RunContext | None
    #: The trace of the request that made the commit; `None` when the commit names none.
    traceparent: str | None = None
    committed_at: str | None
    #: Whether a table's first version holds rows, so that its create is announced as a write.
    commits_rows: bool
    transaction_uuid: str


class RefScan(BaseModel):
    """What a pass found on one branch, or on main."""

    model_config = ConfigDict(frozen=True)

    branch: str | None
    branch_identifier: str | None
    #: The versions to announce, oldest first.
    missing: tuple[Commit, ...] = ()
    #: Versions committed without the catalog, which has no author to announce them for.
    unauthored: tuple[int, ...] = ()
    #: The commits whose recorded author is no longer needed.
    forget: tuple[Commit, ...] = ()
    #: The version up to which nothing is left to announce.
    mark: int | None = None


class RecordedCommits:
    """The commits of one table recorded since `since`, read from the database on the first question and then kept.

    A recorded commit was announced, even when its event was refused later.
    """

    def __init__(self, database: Database, table_uuid: str, *, since: datetime) -> None:
        self._database = database
        self._table = UUID(table_uuid)
        self._since = since
        self._recorded: frozenset[tuple[str, int]] | None = None

    def holds(self, ref: str, version: int) -> bool:
        """Whether `version` was recorded in the window; `ref` is a key of `commit_rows.ref_key`.

        Raises:
            ServiceUnavailableError: The database did not answer.
            InternalError: The database refused the read.
        """
        if self._recorded is None:
            self._recorded = self._database.read_blocking(partial(_recorded, table=self._table, since=self._since))
        return (ref, version) in self._recorded

    def among(self, branch: str | None, branch_identifier: str | None, versions: Sequence[int]) -> frozenset[int]:
        """Which of `versions` the catalog recorded, at any time.

        A version missing from the window is looked up by its key. A restored store stamps every manifest at the restore, so
        a version that looks new there may have been recorded long before.

        Raises:
            ServiceUnavailableError: The database did not answer.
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
    """Main as `(None, None)`, then each branch with its identifier."""
    listed = dataset.branches.list() or {}
    return [(None, None), *((name, versions.identifier_of(listed[name])) for name in sorted(listed))]


def registered_heads(location: str, so: StorageOptions) -> dict[str, int]:
    """The newest version of main and of each branch at `location`, as the marks a registered table starts with.

    The versions a register attaches were committed without the catalog, so a pass must look only at later ones. Empty when
    the location holds no committed version.

    Raises:
        ServiceUnavailableError: The store did not answer.
        InternalError: A version could not be read for any other reason.
    """
    try:
        return _heads_of(location, so)
    except (OSError, ValueError) as exc:
        log.warning("registered_heads_unmarked", extra={"location": location, "error": str(exc)[:300]})
        raise store_refusal(exc, reading=f"marking the heads of the dataset at {location!r}", so="it was not registered") from exc


def _heads_of(location: str, so: StorageOptions) -> dict[str, int]:
    """The newest version of main and of each branch, by `commit_rows.ref_key`.

    Also empty when pylance refuses the dataset's feature flags, because `table_bases.judge_registered_table` refuses it
    with the right error.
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
    """The version log of a branch could not be read, so its mark must stay where it was."""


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
    """Find the versions of `branch` after `mark` that were never announced.

    A version is looked for once it is older than `grace`, which gives its own announcement time to arrive, and until it is
    older than `horizon`, when followers could no longer read one. Its age is the time the store put on its manifest,
    against the store's own clock. The timestamp inside a manifest comes from the writer's clock and may be a day off.

    `announced` answers which of the versions it is given are recorded. `record_of` answers the recorded author for a
    transaction uuid, a version and a branch key. With `authenticates`, a version without a recorded author is counted as
    unauthored, because an announcement names who made the commit; so is one whose operation the catalog never commits.

    Raises:
        ReconcileReadError: The versions could not be listed, or one of them could not be read.
        OSError: The manifest a recorded author names could not be read.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    key = commit_rows.ref_key(branch, branch_identifier)
    ref_location = managed_versions.CommitRef(table_location=location, branch=branch).location
    stamped, at = _stamped_versions(ref_location, so)
    mark = _none_above_the_head(mark, stamped)
    if branch is None and mark is not None and stamped and max(stamped) <= mark:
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
    """`mark`, or `None` when it is above the newest version, so that the branch is read again from its start.

    That happens when the store was restored without its database. Lowering the mark to the newest version instead would
    skip versions nobody has looked at. A version number the restore uses again still counts as announced if the commit that
    first had it was.
    """
    if mark is None or not stamped or mark <= max(stamped):
        return mark
    return None


class _RefReading(BaseModel):
    """What `scan_ref` judges every version of one branch by."""

    model_config = ConfigDict(frozen=True)

    location: str
    so: StorageOptions
    branch: str | None
    branch_identifier: str | None
    key: str
    ref_location: str
    after: datetime
    recorded: frozenset[int]
    record_of: Callable[[str, int, str], commit_rows.CommitAuthor | None]
    authenticates: bool


class _VersionFinding(BaseModel):
    """What is to be done about one version; nothing when every field has its default."""

    model_config = ConfigDict(frozen=True)

    unauthored: bool = False
    forget: Commit | None = None
    missing: Commit | None = None


def _judge_version(reading: _RefReading, handle: lance.LanceDataset, version: int, *, when: datetime) -> _VersionFinding:
    """Judge `version` by the rules of `scan_ref`; `when` is the time the store put on its manifest."""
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
    if announced:
        return _VersionFinding(forget=commit)
    record = reading.record_of(commit.transaction_uuid, version, reading.key)
    caller = _signed_for(record, reading.ref_location, reading.so, version=version)
    if caller is None and reading.authenticates:
        # A record is left here when it names another manifest than the one committed.
        return _VersionFinding(unauthored=True, forget=commit if record is not None else None)
    if caller is None:
        return _VersionFinding(missing=commit)
    return _VersionFinding(missing=commit.model_copy(update={"author": caller.author, "originator": caller.originator}))


def _signed_for(record: commit_rows.CommitAuthor | None, ref_location: str, so: StorageOptions, *, version: int) -> commit_rows.CommitCaller | None:
    """The caller to announce `version` for, or `None` when `record` names another manifest than the committed one.

    A transaction uuid can be read by anyone who can read the table, so without the manifest check a version written under
    another commit's uuid would be announced in that author's name.

    Raises:
        OSError: The manifest committed as `version` could not be read.
    """
    if record is None:
        return None
    if record.manifest is not None and record.manifest != commits.committed_manifest_digest(ref_location, so, version):
        return None
    return record


def _versions_after(root: lance.LanceDataset, location: str, branch: str | None, *, mark: int | None) -> Iterator[tuple[int, lance.LanceDataset]]:
    """Open each version of `branch` after `mark`, oldest first, without those a cleanup removed.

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
    """The `LastModified` of each committed manifest, by version, and the store's clock at the listing.

    A version found under both manifest naming schemes gets the later time.

    Raises:
        ReconcileReadError: The store refused, or could not be reached for, the listing.
    """
    try:
        listing = stored_objects.list_under_at(f"{store_place(ref_location)}/_versions", so)
    except OSError as exc:
        raise ReconcileReadError(f"the versions of {ref_location} could not be listed: {exc}") from exc
    stamped: dict[int, datetime] = {}
    for listed in listing.objects:
        if (version := committed_version(listed.path)) is not None:
            stamped[version] = max(stamped.get(version, listed.modified), listed.modified)
    return stamped, listing.at


class UnidentifiedCommitError(Exception):
    """A version that names no transaction, or whose operation the catalog never commits."""


def _commit_at(handle: lance.LanceDataset, version: int, *, branch: str | None, branch_identifier: str | None) -> Commit | None:
    """The commit at `version`, or `None` for one that is not announced.

    Raises:
        UnidentifiedCommitError: The version names no transaction, or its operation is one the catalog never commits.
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
        # A commit with a malformed run is still announced.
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
    """The lineage operation of a commit that names none itself, from its Lance operation `name`."""
    if branch is None and version == 1:
        return lineage_emit.CREATE_TABLE
    if name == lance.LanceOperation.BaseOperation.__name__:
        # pylance has no class for this one operation the catalog accepts.
        return lineage_emit.COMPACT_TABLE
    return managed_versions.LINEAGE_OPERATION.get(name)


def _only_disarms(operation: object) -> bool:
    """Whether a version only removes `lance.auto_cleanup.*` config keys.

    The catalog commits one of these before a write, to stop Lance deleting old versions, and does not announce it. pylance
    records a removed key as mapped to `None` in `config_updates`.
    """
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
    """What a pass found on one table."""

    model_config = ConfigDict(frozen=True)

    scans: tuple[RefScan, ...] = ()
    #: The keys (`commit_rows.ref_key`) of the branches that could not be read.
    unreadable: tuple[str, ...] = ()


#: Allowance for the clocks of the database, the store and the catalog disagreeing.
_CLOCK_SLACK: Final = timedelta(minutes=10)


def recorded_commits(settings: Settings, database: Database, *, table_uuid: str, now: datetime) -> RecordedCommits:
    """The recorded commits of a table, back to the horizon of a pass made at `now`."""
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
    """Scan main and every branch of the table at `location`, then move their marks and forget the authors no longer needed.

    A branch that cannot be read keeps its mark and is named in `unreadable`.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer. No mark moved and no author was forgotten.
    """
    if not table_objects.holds_a_version(location, so):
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
    """Forget the authors and move the marks in one transaction. Does nothing when the table's row is gone."""
    if not await hold_standing(session, UUID(table_uuid)):
        return
    await commit_rows.forget_authors(session, table_uuid, forgotten)
    await commit_rows.raise_marks(session, table_uuid, raised)
    await commit_rows.lower_marks(session, table_uuid, lowered)
