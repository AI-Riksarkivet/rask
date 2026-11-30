"""Find every committed version whose announcement is not on lineage's feed: the commit is the outbox ([[LH-497]]).

The catalog announces a write after its commit, by writing the event as a row it owes the bus and publishing it (ADR
0230 §7), and a crash between the commit and the row loses the announcement. The version itself is not lost: the catalog recorded the
caller it authorized every commit for (:mod:`lakehouse.records.commit_records`, ADR 0187), a catalog door's commit
names its lineage operation (``rask.operation``), and an announcement's run id is derived from the commit itself
(:mod:`catalog.core.commit_ids`). So each table's own version log is the outbox: a pass reads each ref's versions after
its mark, looks for each on the feed, and hands the caller every version the feed lacks, rebuilt from the version log and
signed for the author recorded, never for the ``rask.author`` a version carries, which any writer that can put a final
manifest can stamp. A version the catalog recorded no author for was committed past every door, and is counted.

ON THE FEED means a row naming the table's uuid, the ref and its incarnation, and the version: name-independent, so a
table renamed since its write is not announced again under its new name. The rows are read off ``provenance$events``
in-process, as the catalog reads any table it governs, bounded below by the oldest commit the pass looks for.

A version is looked for only once it is older than the grace (``LANCE_COMMIT_RECONCILE_GRACE_SECONDS``): the inline
publish and the relay of events owed deliver a commit's own announcement well within it, and an announcement of one
still owed is that row, under the one event id the derived run id gives both, so it goes out once either way.

A REGISTERED table is looked at only after its register ([[LH-550]]). The versions a register attaches were committed
past every door, so the catalog announced none of them and vouches for no ``rask.author`` they carry; the register's own
``register_table`` marker is their announcement. The register door marks each ref at the head it found
(:func:`mark_registered_heads`) before the table's claim makes it one a pass reads.

Every function is BLOCKING IO; callers threadpool it.
"""

import json
import logging
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Final

import lance
from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict

from catalog.core import lineage_emit, run_context, table_objects
from catalog.core.config import CatalogStore, Settings
from catalog.services import maintenance_commits, managed_versions, provenance_namespace
from catalog.services.tables import commits, versions
from lakehouse.events.lineage_events import LANCE_FACET, dataset_uuids
from lakehouse.events.openlineage import BRANCH_IDENTIFIER
from lakehouse.events.signing import SIGNATURE_FACET
from lakehouse.governed import fga_ids
from lakehouse.lancekit import auto_cleanup
from lakehouse.lancekit.base_refs import decoded_path, key_uri, store_of
from lakehouse.lancekit.features import flags_from_open_error
from lakehouse.lancekit.filters import lance_filter
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.lancekit.manifest_names import committed_version
from lakehouse.lancekit.transactions import read_transaction
from lakehouse.problems.outage import store_refusal
from lakehouse.records import commit_records
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions, on_s3


log = logging.getLogger(__name__)

#: Lance operations a version can carry that no door announces: a branch's first version (Lance's own ``create_branch``
#: commits a ``Clone``). A disarm of commit-path cleanup is the other version no door announces (:func:`_only_disarms`).
_UNANNOUNCED: Final = frozenset({"Clone"})
#: The operations a door stamps on a commit the feed announces nothing for: the pass asks for its recorded author, as for
#: any door's commit (ADR 0187), and announces none ([[LH-575]]).
_AUTHORED_UNANNOUNCED: Final = frozenset({maintenance_commits.RAISE_LISTING_FLOOR})


class Commit(BaseModel):
    """One committed version whose announcement the feed lacks, as its version log records it."""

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
    #: The commits whose recorded author is no longer needed: their versions are on the feed, past the horizon, or counted
    #: unauthored.
    forget: tuple[Commit, ...] = ()
    #: The highest version up to which every version is on the feed, unannounced by design, or unauthored.
    mark: int | None = None


class FeedReading:
    """What the feed holds of every table inside one tick's window: read on the first ask and kept for the tick.

    A tick reconciles its tables one after another, so one read serves them all, and a tick in which no table holds a
    version to look for never opens the feed. Measured 2026-11-23 ([[XC-204]]): read once per table, the feed cost one
    request per fragment per table on every tick.

    A row naming a table among its outputs (a run) or as its dataset (a static change) at a version counts, whatever
    the name it used, once ``signer`` signed it: lineage records a signature only from its bus and outbox doors, after
    verifying it, and drops it from every event its HTTP door records ([[LH-576]]). A writer of the table may post an
    event naming any of its versions over HTTP, which would otherwise read as the catalog's announcement and keep a lost
    one from ever being announced. ``signer`` is ``None`` for a catalog that signs nothing, whose announcements carry no
    signature to tell from a posted one's.

    Args:
        location: Where ``provenance$events`` lives.
        so: The store options the feed is opened with.
        since: The oldest ``received_at`` read.
        signer: The identity whose signature makes a row the catalog's announcement; none for a catalog that signs nothing.
    """

    def __init__(self, location: str, so: StorageOptions, *, since: datetime, signer: str | None) -> None:
        self._location = location
        self._so = so
        self._since = since
        self._signer = signer
        self._every_table: dict[str, frozenset[tuple[str, int]]] | None = None
        self._read_again: dict[str, frozenset[tuple[str, int]]] = {}

    def holds(self, table_uuid: str, ref: str, version: int) -> bool:
        """Whether the feed holds the catalog's announcement of ``version`` on ``ref`` (:func:`commit_records.ref_key`'s
        key) of ``table_uuid``.

        The tick's one reading answers a commit it holds. A commit it lacks is looked for again in the table's own rows
        before it is called missing, once a table: a tick reads its tables one after another, so a row that reached the
        feed after the tick's reading, inside the grace its table is judged by, is still found, and only a commit the
        feed lacks at that moment is announced again.
        """
        if self._every_table is None:
            self._every_table = self._read(None)
        if (ref, version) in self._every_table.get(table_uuid, frozenset()):
            return True
        if table_uuid not in self._read_again:
            self._read_again[table_uuid] = self._read(table_uuid).get(table_uuid, frozenset())
        return (ref, version) in self._read_again[table_uuid]

    def _read(self, table_uuid: str | None) -> dict[str, frozenset[tuple[str, int]]]:
        """The commits the feed's rows inside the window announce, by table: of every table, or of ``table_uuid`` alone."""
        feed = open_dataset(self._location, storage_options=self._so.in_clear() or None, session=fresh_session())
        since = self._since.strftime("%Y-%m-%d %H:%M:%S")
        received = t"received_at >= TIMESTAMP {since}"
        rows = lance_filter(received if table_uuid is None else t"array_has(table_uuids, {table_uuid}) AND " + received)
        commits: defaultdict[str, set[tuple[str, int]]] = defaultdict(set)
        for batch in feed.to_batches(columns=["event", "table_uuids"], filter=rows):
            for text, named_tables in zip(batch.column("event").to_pylist(), batch.column("table_uuids").to_pylist(), strict=True):
                try:
                    event = json.loads(text)
                except TypeError, ValueError:
                    continue
                if self._signer is not None and _signed_by(event) != self._signer:
                    continue
                for named in named_tables or []:
                    commits[named].update(_commits_named(event, named))
        return {named: frozenset(found) for named, found in commits.items()}


def feed_reading(settings: Settings, so: StorageOptions, *, feed: str, now: datetime) -> FeedReading:
    """The reading of the feed at ``feed`` one tick at ``now`` reconciles every table against: back to the horizon
    (``LANCE_COMMIT_RECONCILE_HORIZON_SECONDS``) and a slack before it."""
    since = now - timedelta(seconds=settings.commit_reconcile_horizon_seconds) - _FEED_SLACK
    return FeedReading(feed, so, since=since, signer=settings.signing_identity or None)


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _signed_by(event: dict[str, Any]) -> str | None:
    """The identity whose signature an event recorded on the feed carries, on its run or, for a static change, its dataset."""
    for holder in ("run", "dataset"):
        signature = _mapping(_mapping(_mapping(event.get(holder)).get("facets")).get(SIGNATURE_FACET))
        if isinstance(identity := signature.get("identity"), str):
            return identity
    return None


def _commits_named(event: dict[str, Any], table_uuid: str) -> Iterator[tuple[str, int]]:
    run_lance = _mapping(_mapping(_mapping(event.get("run")).get("facets")).get(LANCE_FACET))
    outputs = event.get("outputs")
    datasets: list[object] = [*outputs] if isinstance(outputs, list) else []
    if isinstance(event.get("dataset"), dict):
        datasets.append(event["dataset"])
    for dataset in datasets:
        if not isinstance(dataset, dict) or dataset_uuids(dataset).table_uuid != table_uuid:
            continue
        facets = _mapping(dataset.get("facets"))
        named = {**run_lance, **_mapping(facets.get(LANCE_FACET))}
        raw = _mapping(facets.get("version")).get("datasetVersion", named.get("version"))
        try:
            version = int(str(raw))
        except ValueError:
            continue
        ref = named.get("ref") if isinstance(named.get("ref"), str) else None
        identifier = named.get(BRANCH_IDENTIFIER) if isinstance(named.get(BRANCH_IDENTIFIER), str) else None
        yield commit_records.ref_key(ref, identifier), version


def _listed_refs(dataset: lance.LanceDataset) -> list[tuple[str | None, str | None]]:
    """Main, then each branch ``dataset`` lists, with the incarnation the same listing records: the one key a pass and a
    register's marks both read a ref by."""
    listed = dataset.branches.list() or {}
    return [(None, None), *((name, versions.identifier_of(listed[name])) for name in sorted(listed))]


def mark_registered_heads(settings: CatalogStore, so: StorageOptions, *, location: str, table_uuid: str) -> None:
    """Mark every ref of the dataset at ``location`` at its head, under ``table_uuid``: a pass then looks only for the
    commits made after the register that attaches it ([[LH-550]]).

    Each ref is keyed as :func:`reconcile_table` keys it, main and each branch by its incarnation. A location holding no
    committed version has no head to mark, and a pass finds nothing there until a commit lands.

    Raises:
        ServiceUnavailableError: The store did not answer a read of a ref's head or the mark's write; no mark was written.
        InternalError: A ref's head could not be read, or the mark could not be written, for any other reason; no mark
            was written.
    """
    try:
        heads = _registered_heads(location, so)
        if heads:
            commit_records.write_marks(settings.registry_root, settings.storage_options(), table_uuid, marks=commit_records.CommitMarks(refs=heads))
    except (OSError, ValueError) as exc:
        log.warning("registered_heads_unmarked", extra={"location": location, "error": str(exc)[:300]})
        raise store_refusal(exc, reading=f"marking the heads of the dataset at {location!r}", so="it was not registered") from exc


def _registered_heads(location: str, so: StorageOptions) -> dict[str, int]:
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
        commit_records.ref_key(branch, identifier): (dataset if branch is None else dataset.checkout_version((branch, None))).version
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
    announced: Callable[[str, int], bool],
    horizon: timedelta,
    grace: timedelta,
    record_of: Callable[[str, int, str], commit_records.CommitAuthor | None],
    authenticates: bool,
    unannounced: Callable[[str], bool],
) -> RefScan:
    """Every version of ``branch`` after ``mark``, older than ``grace`` and younger than ``horizon``, that the feed
    (``announced``, asked a ref's key and a version) lacks. ``root`` is the table at ``location``, opened; ``announced``
    is asked only once a version has to be looked for, so a ref with nothing after its mark costs no read of the feed.

    A VERSION'S AGE IS THE STORE'S (ADR 0179): the time the store stamped on its ``_versions/`` manifest
    (``LastModified``) against the store's own clock at one listing of the ref's ``_versions/``, the listing
    ``ListTableVersions`` itself reads (``lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md`` §
    ListTableVersions). Never the manifest's own ``timestamp``, which its writer wrote on its own clock: a writer whose
    clock ran a day behind made each of its versions read as past the horizon, confirmed unread and never announced.

    A version on the feed is confirmed, whoever made it. The horizon is the feed's retention: a version older is past it,
    so the feed may hold no row for it and the pass confirms it unread. ``record_of`` answers,
    for a transaction's uuid, the version it holds and the ref's key, the record of the author the catalog authorized that
    commit there for, the only author a re-announcement is signed for (ADR 0187), and only when the version holds the
    manifest the record names, if it names one: a version's own ``rask.author`` is whatever its writer stamped, and its
    transaction's uuid is one every reader of the table sees. ``authenticates`` is whether the
    catalog authenticates its callers: where it does, a missing version the catalog recorded no author for was committed
    past every door, and is counted rather than announced, since an announcement must name who made it; so is a version
    whose transaction cannot be read, or whose operation no door commits. ``unannounced`` answers, for an operation,
    whether the emitter leaves it unannounced on this table (a row write in the provenance namespace,
    `catalog.services.provenance_namespace`), which the feed then holds no row for and the catalog keeps no author for.
    A version of an operation a door stamps and the feed announces nothing for (:data:`_AUTHORED_UNANNOUNCED`, a floor
    raise) is confirmed once its author is recorded, and counted otherwise, never announced.

    Raises:
        ReconcileReadError: The ref's ``_versions/`` could not be listed, or a retained version could not be read or is
            not in that listing; the mark stops before it.
        OSError: A recorded author, or the manifest it names, could not be read.
        commit_records.UnreadableAuthorRecordError: An author record is kept for a version and does not read as one.
    """
    key = commit_records.ref_key(branch, branch_identifier)
    ref_location = managed_versions.CommitRef(table_location=location, branch=branch).location
    stamped, at = _stamped_versions(ref_location, so)
    if branch is None and mark is not None and stamped and max(stamped) <= mark:
        # Main's own listing holds no manifest after the mark, so the ref's version log is not read for one.
        return RefScan(branch=branch, branch_identifier=branch_identifier, mark=mark)
    after, before = at - horizon, at - grace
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
        announced=announced,
        record_of=record_of,
        authenticates=authenticates,
        unannounced=unannounced,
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
    # Whether the feed holds the ref's commit at a version: asked only for a version being judged, so a ref with
    # nothing to look for reads no feed.
    announced: Callable[[str, int], bool]
    record_of: Callable[[str, int, str], commit_records.CommitAuthor | None]
    authenticates: bool
    unannounced: Callable[[str], bool]


class _VersionFinding(BaseModel):
    """What one version is to a pass: counted unauthored, an author record to forget, a version to announce."""

    model_config = ConfigDict(frozen=True)

    unauthored: bool = False
    forget: Commit | None = None
    missing: Commit | None = None


def _judge_version(reading: _RefReading, handle: lance.LanceDataset, version: int, *, when: datetime) -> _VersionFinding:
    """What :func:`scan_ref` makes of ``version``, read through ``handle`` and stamped ``when``, by the rules it states."""
    on_feed = when < reading.after or reading.announced(reading.key, version)
    try:
        commit = _commit_at(handle, version, branch=reading.branch, branch_identifier=reading.branch_identifier)
    except UnidentifiedCommitError as exc:
        if not on_feed and reading.authenticates:
            log.warning("commit_reconcile_unidentified", extra={"location": reading.location, "branch": reading.branch, "version": version, "error": str(exc)})
            return _VersionFinding(unauthored=True)
        commit = None
    if commit is None or reading.unannounced(commit.operation):
        return _VersionFinding()
    if commit.operation in _AUTHORED_UNANNOUNCED:
        record = reading.record_of(commit.transaction_uuid, version, reading.key)
        counted = _signed_for(record, reading.ref_location, reading.so, version=version) is None and reading.authenticates
        return _VersionFinding(unauthored=counted, forget=commit if record is not None else None)
    if on_feed:
        return _VersionFinding(forget=commit)
    record = reading.record_of(commit.transaction_uuid, version, reading.key)
    author = _signed_for(record, reading.ref_location, reading.so, version=version)
    if author is None and reading.authenticates:
        # This ref's record for other bytes signs nothing, and is not needed once the version is counted.
        return _VersionFinding(unauthored=True, forget=commit if record is not None else None)
    return _VersionFinding(missing=commit.model_copy(update={"author": author}))


def _signed_for(record: commit_records.CommitAuthor | None, ref_location: str, so: StorageOptions, *, version: int) -> str | None:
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
    transaction = read_transaction(handle, version)
    if transaction is None:
        raise UnidentifiedCommitError(f"version {version} names no transaction")
    properties = dict(transaction.transaction_properties or {})
    name = type(transaction.operation).__name__
    if name in _UNANNOUNCED or _only_disarms(transaction.operation):
        return None
    operation = properties.get(run_context.OPERATION_PROPERTY) or _operation_of(name, version=version, branch=branch)
    if operation is None:
        raise UnidentifiedCommitError(f"version {version} commits a {name}, which no door commits")
    stock = {key: value for key, value in properties.items() if key not in {run_context.OPERATION_PROPERTY, run_context.TRACEPARENT_PROPERTY}}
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
    and no feed announces ([[LH-245]]). It deletes nothing and reaches no row, so it needs no author. Any other config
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


#: How much earlier than the horizon the feed is read: a row is received after its commit, never before, but the store's
#: clock and the catalog's may disagree.
_FEED_SLACK: Final = timedelta(minutes=10)


def reconcile_table(
    settings: Settings,
    so: StorageOptions,
    *,
    segments: list[str],
    location: str,
    table_uuid: str,
    on_feed: FeedReading,
) -> TableReconcile:
    """Scan every ref of the table at ``location`` against the tick's reading of the feed, forget the recorded author of every commit
    the scan confirmed, and keep each mark it confirmed.

    The window is the grace (``LANCE_COMMIT_RECONCILE_GRACE_SECONDS``) at the young end and the horizon
    (``LANCE_COMMIT_RECONCILE_HORIZON_SECONDS``, inside the feed's retention) at the old end. A ref whose log cannot be
    read keeps the mark it had and is named in ``unreadable``. A table only declared has no ref to read.
    """
    if not table_objects.holds_a_version(location, so):
        # A table only declared holds no version, so nothing of it was announced or lost.
        return TableReconcile()
    control, control_so = settings.registry_root, settings.storage_options()
    marks = commit_records.read_marks(control, control_so, table_uuid)
    root = open_dataset(location, storage_options=so.in_clear() or None, session=fresh_session())
    parent = fga_ids.parent_namespace_id(segments) or ""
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
                    mark=marks.refs.get(commit_records.ref_key(branch, identifier)),
                    announced=partial(on_feed.holds, table_uuid),
                    horizon=timedelta(seconds=settings.commit_reconcile_horizon_seconds),
                    grace=timedelta(seconds=settings.commit_reconcile_grace_seconds),
                    record_of=lambda transaction_uuid, version, ref: commit_records.recorded(
                        control, control_so, table_uuid, transaction_uuid=transaction_uuid, version=version, ref=ref
                    ),
                    authenticates=settings.oidc_enabled,
                    unannounced=lambda operation: provenance_namespace.is_unannounced(parent, operation, settings),
                )
            )
        except (ReconcileReadError, commit_records.UnreadableAuthorRecordError) as exc:
            log.error("commit_reconcile_ref_unreadable", extra={"table": segments, "branch": branch, "error": str(exc)[:300]})
            unreadable.append(commit_records.ref_key(branch, identifier))
    kept: dict[str, int] = {}
    for scan in scans:
        mark = _forgotten_up_to(scan, control, control_so, table_uuid=table_uuid)
        if mark is not None:
            kept[commit_records.ref_key(scan.branch, scan.branch_identifier)] = mark
    if any(marks.refs.get(key) != value for key, value in kept.items()):
        commit_records.write_marks(control, control_so, table_uuid, marks=commit_records.CommitMarks(refs={**marks.refs, **kept}))
    return TableReconcile(scans=tuple(scans), unreadable=tuple(unreadable))


def _forgotten_up_to(scan: RefScan, control: str, control_so: StorageOptions, *, table_uuid: str) -> int | None:
    """Forget the recorded author of each commit ``scan`` confirmed on the feed; answer the ref's mark, held below the
    first version whose record the store refused to delete, so the next pass reads that version and forgets it then."""
    mark = scan.mark
    for commit in scan.forget:
        try:
            commit_records.forget_author(control, control_so, table_uuid, transaction_uuid=commit.transaction_uuid, version=commit.version)
        except OSError as exc:
            log.warning("commit_author_unforgotten", extra={"table": table_uuid, "version": commit.version, "branch": scan.branch, "error": str(exc)[:300]})
            if mark is not None and commit.version <= mark:
                mark = commit.version - 1
    return mark
