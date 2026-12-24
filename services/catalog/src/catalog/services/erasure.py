"""Checks that the data of an erased subject is gone from a table, and deletes the old versions that still have it.

Deleting rows from main leaves them readable in branches, tags and old versions. A job outside the catalog removes them
from the head of every branch: it deletes the rows, compacts the fragments they were in, and drops the user indexes
(ADR 0163). `verify` then

1. lists the subject's data outside the table's own files, which nothing here can delete;
2. checks the head of main and of every branch;
3. deletes the tags on versions with the subject's data, once every head is clean;
4. cleans up the history of each clean branch, the deepest branch first, because a branch keeps the version it was
   created from;
5. checks every version that is left;
6. lists the tables that were derived from this one.

Rows hidden by a deletion vector and keys in an index count as the subject's data, although no query returns them.
Whatever cannot be read counts as not erased.

Some files can stay behind unreported: Lance's cleanup misses transaction and deletion files newer than the oldest
version it keeps, and files younger than 7 days that no version uses. Maintenance's orphan check deletes those later.
An external payload is only reported if a version that still exists at the start points at it.
"""

import logging
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, cast

import lance
import pyarrow as pa
import pyarrow.fs as pafs
from lance_namespace import InvalidInputError, ServiceUnavailableError, UnsupportedOperationError
from pydantic import BaseModel, ConfigDict, Field

from catalog.core.blobs import EXTERNAL_KIND, blob_descriptors, holds_blob
from catalog.core.expression_bounds import Built, refuse_unbounded_expressions
from catalog.core.expression_reads import rows_a_batch_building
from catalog.core.lance_refusals import caller_sql
from catalog.core.scan_bounds import row_width
from catalog.core.version_retention import MAIN_BRANCH, recorded_branch
from lakehouse.lancekit import branch_layout
from lakehouse.lancekit.base_refs import normalise
from lakehouse.lancekit.features import describe_gc_unsupported_flags, manifest_feature_flags
from lakehouse.records import clone_sources
from lakehouse.records.history_holds import HistoryFencedError, HistoryWork, Hold, TableHistory
from lakehouse.storage import stored_objects
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

#: The outcomes with which a surface keeps the erasure from being complete.
OPEN_OUTCOMES: Final = frozenset({"failed", "skipped", "held"})

#: The surface for derived tables that cannot be named, because they could not be read or the reader may not see them.
DERIVED: Final = "derived"

_DERIVED_PREFIX: Final = f"{DERIVED}:"
_HELD_BY_A_CLONE: Final = (
    "are registered clones' tags: a clone reads these versions through this table's files, so each tag goes when its clone is dropped "
    "or deregistered, and the erasure finishes after that"
)


class SurfaceResult(BaseModel):
    """What the verification found or did in one place that can have the subject's data."""

    surface: str = Field(
        description=(
            "The place. In these names `<ref>` is `main` or the name of a branch. The newest version of a ref: `main` or `branch:<name>` (its "
            "rows), `compact:<ref>` (rows that are deleted but still in its files) and `index:<ref>` (its user indexes). The history: "
            "`tag:<name>`, `history:<ref>` and `dangling:<ref>@<version>`. Data outside the table's own files: `data_base:<name>`, "
            "`external_base:<name>`, `mem_wal`, and `bases:<ref>` where that data could not be looked up. Tables whose writes declared this "
            "table as an input: `derived:<uuid>`, and `derived` for those that could not be read or that you may not see. The verification "
            "itself: `branches` and `tags` (listing them) and `verify`. `notice` is telling the table's owners about a scheduled release."
        )
    )
    outcome: str = Field(
        description=(
            "`clean`: no data of the subject. `untagged`: the tag was deleted. `retained`: the tag stays, because a query of its "
            "version returns no row of the subject. `reclaimed`: old versions were deleted. `failed`: the erasure job still has work "
            "here, a step failed, or a derived table has no erasure that follows this one. `skipped`: not tried, because an earlier "
            "step on the same ref is still owed, or because it would destroy history while the subject's data stays. `held`: the data "
            "is in files that the catalog does not delete, or a registered clone still reads the tagged version; `detail` says which. "
            "`dangling`: a version that is listed but cannot be read, and that has no data of the subject. `followed`: an erasure on "
            "the derived table follows this one. `gone`: the derived table was dropped with its data, or another table has its "
            "location."
        )
    )
    detail: str = Field(default="", description="The reason, and what has to happen next.")


class Pin(BaseModel):
    """A branch or tag that has to be deleted before the erasure can finish."""

    ref: str = Field(description="`branch:<name>` or `tag:<name>`.")
    holds: str = Field(
        description=(
            "The version that the tag points at or that the branch was created from, as `<ref>@<version>`. If it is not in "
            "`residual_versions`, it keeps one of those indirectly, or has to be deleted before another entry can be."
        )
    )


class DroppedTag(BaseModel):
    """A tag that was deleted because its version had the subject's data or could not be read."""

    tag: str = Field(description="The tag's name.")
    branch: str | None = Field(description="The branch that the tag's version is on. Null for main, or if the tag could not be read.")


class PinRelease(BaseModel):
    """The scheduled deletion of everything in `pinned_by`."""

    release_id: str = Field(description="The id of the release.")
    due_at: datetime = Field(description="When the release runs, a grace period after the erasure. It cannot be cancelled or postponed.")
    refs: list[str] = Field(
        description=(
            "The tags and branches it releases, named as in `pinned_by`. Every tag is deleted. Every branch, with the branches created from "
            "it, is deleted and created again from the newest version of main, so its own commits are lost, and so are the tags on it."
        )
    )
    notified: list[str] = Field(description="Who was told: the requester, then the table's owners.")
    bound: str = Field(description="What has to happen before the subject's data can be gone from storage. The release is the first condition.")


class ErasureReport(BaseModel):
    """How far the erasure of one subject has come, for every place in the table that can have its data."""

    table: str = Field(description="The id of the table.")
    predicate: str = Field(description="The filter that matches the subject's rows.")
    surfaces: list[SurfaceResult] = Field(default_factory=list, description="Every place that was checked or changed, in that order.")
    versions_reclaimed: int = Field(default=0, description="How many old versions were deleted. Zero is no failure: versions in the retention period stay.")
    bytes_reclaimed: int = Field(default=0, description="How many bytes were freed.")
    derived_scope: str = Field(
        default=(
            "A table is derived from this one when a run writing it declared this table, or a table derived from it, among its inputs. "
            "A write that declared no inputs derives from nothing: what it wrote lies outside this erasure's guarantee."
        ),
        description="Which tables the `derived:` surfaces cover, and what the erasure does not cover.",
    )
    untagged: list[DroppedTag] = Field(
        default_factory=list,
        description="Every tag that this verification deleted. Each one is announced as a `table_tag_deleted` control event.",
    )
    residual_versions: list[str] = Field(
        default_factory=list,
        description=(
            "The versions that still have the subject's data, in visible rows, in deleted rows or in an index, or that could not be read. "
            "Each is `<ref>@<version>`, with `main` for main. The erasure is not complete while there are any."
        ),
    )
    pinned_by: list[Pin] = Field(
        default_factory=list,
        description=(
            "The tags and branches that keep residual versions, in the order in which they can be deleted. A branch is listed only if its "
            "newest version still uses the files of a residual version, together with the branches created from it and their tags. Where "
            "the history of a ref was not cleaned up, nothing is listed for its versions; its `history:` surface has the reason."
        ),
    )
    held_by_retention: list[str] = Field(
        default_factory=list,
        description="The residual versions that the retention period keeps. A verification after it has passed deletes them.",
    )
    release: PinRelease | None = Field(
        default=None,
        description="The scheduled release, if this verification settled the erasure and `pinned_by` is not empty. Null otherwise.",
    )
    complete: bool = Field(
        default=False,
        description=(
            "True only if no surface is `failed`, `skipped` or `held`. Use this field, and never the status code, to tell a person that "
            "their data is erased. `dangling` surfaces can remain; they have no data of the subject."
        ),
    )
    settled: bool = Field(
        default=False,
        description=(
            "True if nothing but the tags and branches in `pinned_by` keeps any of the subject's data. The catalog schedules their release, and "
            "the erasure obligation ends. False while the retention period keeps a version, a version could not be read, or any surface other "
            "than `verify` is `failed`, `skipped` or `held`."
        ),
    )


def plan(dataset: lance.LanceDataset, predicate: str) -> None:
    """Check that Lance can evaluate a predicate, before anything is recorded or deleted for it.

    Raises:
        InvalidInputError: Lance refuses it, or it could exhaust the process.
        ServiceUnavailableError: The store did not answer.
    """
    _plan(dataset, _judged(predicate))


class _Predicate(BaseModel):
    """The filter that matches the subject's rows, judged once for the many versions it is asked of."""

    model_config = ConfigDict(frozen=True)

    sql: str
    built: Built


def _judged(predicate: str) -> _Predicate:
    [built] = refuse_unbounded_expressions([("predicate", predicate)])
    return _Predicate(sql=predicate, built=built)


def ref_heads(dataset: lance.LanceDataset) -> dict[str, int]:
    """Return the newest version of main and of every branch.

    If the branches cannot be listed, only main is returned; `verify` then reports a failed `branches` surface.
    """
    heads: dict[str, int] = {MAIN_BRANCH: int(_head(dataset, None).version)}
    for name in sorted(_branches(dataset) or {}):
        heads[name] = int(_head(dataset, name).version)
    return heads


def derived_surface(key: str) -> str:
    """Return the surface of the derived table with this uuid."""
    return f"{_DERIVED_PREFIX}{key}"


def derived_key(surface: str) -> str | None:
    """Return the uuid of a derived table's surface, or `None` for any other surface."""
    return surface.removeprefix(_DERIVED_PREFIX) if surface.startswith(_DERIVED_PREFIX) else None


def shown(surfaces: Sequence[SurfaceResult], *, hidden: Collection[str]) -> list[SurfaceResult]:
    """Leave out the derived tables that a reader may not see.

    One `derived` surface says how many of them keep the erasure open. Never give their uuids or their names.

    Args:
        surfaces: The surfaces of a report.
        hidden: The uuids of the tables that the reader may not see.
    """
    owed = sum(1 for surface in surfaces if derived_key(surface.surface) in hidden and surface.outcome in OPEN_OUTCOMES)
    detail = f"tables derived from this one that you may not see, and that no erasure obligation follows this one on: {owed}"
    kept: list[SurfaceResult] = []
    counted = False
    for surface in surfaces:
        key = derived_key(surface.surface)
        if key is None or key not in hidden:
            kept.append(surface)
        elif surface.outcome in OPEN_OUTCOMES and not counted:
            kept.append(SurfaceResult(surface=DERIVED, outcome="failed", detail=detail))
            counted = True
    return kept


def verify(
    dataset: lance.LanceDataset,
    *,
    reopen: Callable[[], lance.LanceDataset],
    storage_options: StorageOptions,
    table: str,
    predicate: str,
    retention: timedelta,
    trusted: Mapping[str, int],
    history: TableHistory | None,
    derived: Callable[[], Sequence[SurfaceResult]],
) -> ErasureReport:
    """Check a table for a subject's data, delete the old versions that have it, and report what is left.

    The module's docstring has the steps. When one fails, that is a surface in the report and the others still run, so
    that the report covers the whole table. The errors below come before anything is deleted.

    Args:
        dataset: The table, opened on main.
        reopen: Opens main again in a new Lance session. A session that has read a version keeps answering for it after
            its files are gone (pylance 15.0.0), so the final check needs a new one.
        storage_options: The storage options.
        table: The table's id, for the report.
        predicate: The filter that matches the subject's rows.
        retention: How old a version must be to be deleted.
        trusted: The newest version of each ref when the erasure was requested, from `ref_heads`. Whoever commits an
            index says what it was built from, and the job could say so falsely. So an index counts as free of the
            subject only if it was committed up to that version.
        history: Keeps other work off the table's history during the cleanup, or `None` for no such protection.
        derived: Returns a surface for each table derived from this one.

    Raises:
        InvalidInputError: Lance refuses the predicate, or it could exhaust the process.
        ServiceUnavailableError: The store did not answer when the predicate was tried.
    """
    judged = _judged(predicate)
    _plan(dataset, judged)
    report = ErasureReport(table=table, predicate=predicate)
    listed = _branches(dataset)
    if listed is None:
        report.surfaces.append(
            SurfaceResult(surface="branches", outcome="failed", detail="the branch list could not be read, so no branch was judged, reclaimed or verified")
        )
    branches = listed or {}
    # Before the cleanup, because old versions can be the last to name an external file.
    _record_held(report, dataset, [*branches, None], predicate=judged, storage_options=storage_options)

    # Also before the cleanup: it deletes the transactions that show what an index was built from.
    clean, proved = _judge_heads(report, dataset, branches, predicate=judged, trusted=trusted)
    deepest_first: list[str | None] = [*sorted(branches, key=lambda name: (-_depth(name, branches), name)), None]
    _drop_subject_tags(report, dataset, every_head_clean=listed is not None and clean == {*branches, None}, predicate=judged)

    cutoffs = _reclaim(report, dataset, deepest_first, clean=clean, retention=retention, history=history, storage_options=storage_options)

    # Tags and versions may be gone by now, so an error here must not lose the report.
    try:
        cold = reopen()
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_verify_unopened", extra={"table": table, "error_type": type(exc).__name__})
        detail = "the verification could not open the table on a fresh session; nothing was verified"
        report.surfaces.append(SurfaceResult(surface="verify", outcome="failed", detail=detail))
        pins_alone = False
    else:
        pins_alone = _verify(report, _History(cold, cutoffs, trusted, rebuilt=frozenset(proved)), first_listing=listed, predicate=judged)

    try:
        report.surfaces.extend(derived())
    except Exception as exc:  # noqa: BLE001 — the report must not be lost
        log.warning("erasure_derived_unjudged", extra={"table": table, "error_type": type(exc).__name__})
        report.surfaces.append(SurfaceResult(surface=DERIVED, outcome="failed", detail="the tables derived from it could not be judged"))

    report.complete = not [surface for surface in report.surfaces if surface.outcome in OPEN_OUTCOMES]
    report.settled = pins_alone and not [surface for surface in report.surfaces if surface.outcome in OPEN_OUTCOMES and surface.surface != "verify"]
    return report


def _judge_heads(
    report: ErasureReport, dataset: lance.LanceDataset, branches: Collection[str], *, predicate: _Predicate, trusted: Mapping[str, int]
) -> tuple[set[str | None], set[str]]:
    """Check every head. Return the clean refs, and the index segments that were found free of the subject on them."""
    history = _History(dataset, {}, trusted)
    history.refs = [None, *sorted(branches)]
    listing = _StorageListing(dataset)
    clean: set[str | None] = set()
    proved: set[str] = set()
    for ref in [*branches, None]:
        if (segments := _judge_head(report, history, listing, ref=ref, predicate=predicate)) is not None:
            clean.add(ref)
            proved |= segments
    return clean, proved


def _drop_subject_tags(report: ErasureReport, dataset: lance.LanceDataset, *, every_head_clean: bool, predicate: _Predicate) -> None:
    """Delete the tags on versions that have the subject's rows or cannot be read.

    Other tags stay, because people use them to find the exact data they once worked with. While a head is not clean,
    all of them stay: the version could still be kept by something else, and the tag would be lost for nothing.
    """
    tags = _tags(dataset)
    if tags is None:
        detail = "the tag list could not be read, so no tag was judged or dropped, and one may still pin the subject"
        report.surfaces.append(SurfaceResult(surface="tags", outcome="failed", detail=detail))
        return
    for name, reference in tags.items():
        if name.startswith(clone_sources.TAG_PREFIX):
            # Never delete these: a clone has no copy of its own of the files in this version (ADR 0198).
            report.surfaces.append(SurfaceResult(surface=f"tag:{name}", outcome="held", detail=_HELD_BY_A_CLONE))
            continue
        if not every_head_clean:
            detail = "kept: not every head is clean, so dropping it could destroy a reproducibility pointer while the subject stays"
            report.surfaces.append(SurfaceResult(surface=f"tag:{name}", outcome="skipped", detail=detail))
            continue
        if reference is not None and _answers(dataset, reference, predicate) is False:
            report.surfaces.append(SurfaceResult(surface=f"tag:{name}", outcome="retained", detail=f"{_name(reference)} does not hold the subject"))
            continue
        try:
            dataset.tags.delete(name)
            report.surfaces.append(SurfaceResult(surface=f"tag:{name}", outcome="untagged"))
            report.untagged.append(DroppedTag(tag=name, branch=reference[0] if reference is not None else None))
        except Exception as exc:  # noqa: BLE001
            log.warning("erasure_tag_failed", extra={"table": report.table, "tag": name, "error_type": type(exc).__name__})
            report.surfaces.append(SurfaceResult(surface=f"tag:{name}", outcome="failed", detail="the tag could not be deleted"))


def _judge_head(report: ErasureReport, history: _History, listing: _StorageListing, *, ref: str | None, predicate: _Predicate) -> frozenset[str] | None:
    """Report on the head of one ref, and return its index segments, or `None` if it is not clean.

    There is one surface for each step of the job: the delete, the compaction and the indexes. Those after the first
    unfinished step are `skipped`.
    """
    delete, compact, index = _label_surface(ref), f"compact:{_label(ref)}", f"index:{_label(ref)}"
    try:
        head = max(history.versions(ref))
    except Exception as exc:  # noqa: BLE001 — one ref's failure must not hide the others
        log.warning("erasure_head_unread", extra={"table": report.table, "ref": _label(ref), "error_type": type(exc).__name__})
        report.surfaces.append(SurfaceResult(surface=delete, outcome="failed", detail="the head could not be read"))
        return None
    verdict = _probe((ref, head), history, predicate, listing=listing)
    if verdict in {_Verdict.ANSWERS, _Verdict.UNREADABLE}:
        report.surfaces.append(SurfaceResult(surface=delete, outcome="failed", detail=_owed((ref, head), verdict)))
        report.surfaces.extend(SurfaceResult(surface=surface, outcome="skipped", detail=_UNJUDGED) for surface in (compact, index))
        return None
    report.surfaces.append(SurfaceResult(surface=delete, outcome="clean"))
    if verdict is _Verdict.HIDDEN:
        report.surfaces.append(SurfaceResult(surface=compact, outcome="failed", detail=_owed((ref, head), verdict)))
        report.surfaces.append(SurfaceResult(surface=index, outcome="skipped", detail=_UNJUDGED))
        return None
    report.surfaces.append(SurfaceResult(surface=compact, outcome="clean"))
    if verdict is _Verdict.INDEXED:
        report.surfaces.append(SurfaceResult(surface=index, outcome="failed", detail=_owed((ref, head), verdict)))
        return None
    report.surfaces.append(SurfaceResult(surface=index, outcome="clean"))
    return frozenset(_segments(history.cold.checkout_version((ref, head))))


def _owed(head: _Reference, verdict: _Verdict) -> str:
    return f"{_name(head)} {_OWED[verdict]}"


def _label_surface(ref: str | None) -> str:
    return MAIN_BRANCH if ref is None else f"branch:{ref}"


def _reclaim(
    report: ErasureReport,
    dataset: lance.LanceDataset,
    deepest_first: Sequence[str | None],
    *,
    clean: Collection[str | None],
    retention: timedelta,
    history: TableHistory | None,
    storage_options: StorageOptions,
) -> dict[str | None, datetime]:
    """Delete the old versions of every clean ref, and return the cutoff time of each ref that was cleaned up.

    The history is held meanwhile. Lance reads the tags and branches once per cleanup, so it could delete the version of
    one that is created during it. If other work holds the history, nothing is deleted and every ref is `failed`.
    """
    if history is None:
        return _reclaim_refs(report, dataset, deepest_first, clean=clean, retention=retention, storage_options=storage_options, hold=None)
    try:
        with history.held(HistoryWork.RECLAIM) as hold:
            return _reclaim_refs(report, dataset, deepest_first, clean=clean, retention=retention, storage_options=storage_options, hold=hold)
    except HistoryFencedError as exc:
        log.info("erasure_history_fenced", extra={"table": report.table, "error_type": type(exc).__name__})
        report.surfaces += [
            SurfaceResult(surface=f"history:{_label(ref)}", outcome="failed", detail="the table's history is held by other work; not reclaimed")
            for ref in deepest_first
        ]
        return {}


def _reclaim_refs(
    report: ErasureReport,
    dataset: lance.LanceDataset,
    deepest_first: Sequence[str | None],
    *,
    clean: Collection[str | None],
    retention: timedelta,
    storage_options: StorageOptions,
    hold: Hold | None,
) -> dict[str | None, datetime]:
    """Do the work of `_reclaim`. Once the hold is lost, no further ref is cleaned up."""
    cutoffs: dict[str | None, datetime] = {}
    for ref in deepest_first:
        surface = f"history:{_label(ref)}"
        if ref not in clean:
            detail = "not reclaimed: this ref's head still holds the subject, so its history would go while the subject's bytes stay in its live files"
            report.surfaces.append(SurfaceResult(surface=surface, outcome="skipped", detail=detail))
            continue
        if hold is not None and hold.lost:
            report.surfaces.append(SurfaceResult(surface=surface, outcome="failed", detail="the table's history was no longer held; not reclaimed"))
            continue
        try:
            handle = _head(dataset, ref)
            if (refused := describe_gc_unsupported_flags(*manifest_feature_flags(handle))) is not None:
                log.warning("erasure_cleanup_refused", extra={"table": report.table, "ref": _label(ref), "reason": refused})
                report.surfaces.append(SurfaceResult(surface=surface, outcome="failed", detail=f"maintenance refused: {refused}. Not reclaimed."))
                continue
            with stored_objects.recording_removed_transactions(store_place(branch_layout.ref_root(dataset.uri, ref)), storage_options):
                # Never pass `delete_unverified`: it can delete the files of a write that is still running, whose commit
                # then cannot be read. `error_if_tagged_old_versions` would refuse the whole cleanup for one tag.
                stats = handle.cleanup_old_versions(retention, error_if_tagged_old_versions=False)
            # After the cleanup, so that this is never earlier than the cutoff that Lance computed itself.
            cutoffs[ref] = datetime.now(UTC) - retention
            versions, freed = int(getattr(stats, "old_versions", 0) or 0), int(getattr(stats, "bytes_removed", 0) or 0)
            report.versions_reclaimed += versions
            report.bytes_reclaimed += freed
            report.surfaces.append(SurfaceResult(surface=surface, outcome="reclaimed", detail=f"{versions} versions, {freed} bytes"))
        except Exception as exc:  # noqa: BLE001
            log.warning("erasure_cleanup_failed", extra={"table": report.table, "ref": _label(ref), "error_type": type(exc).__name__})
            report.surfaces.append(SurfaceResult(surface=surface, outcome="failed", detail="the ref's old versions could not be reclaimed"))
    return cutoffs


def _plan(dataset: lance.LanceDataset, predicate: _Predicate) -> None:
    """Try the predicate on main. One that uses a column of a branch only is refused."""
    try:
        # Do not use `count_rows`: it refuses a filter on `_rowid`, which a scan accepts (pylance 12.0.0).
        with caller_sql("invalid erasure predicate"):
            batch_rows = rows_a_batch_building(dataset, "predicate", [predicate.built])
            dataset.to_table(columns=[], filter=predicate.sql, with_row_id=True, limit=1, batch_size=batch_rows)
    except UnsupportedOperationError as exc:  # an aggregate, which this door calls a bad predicate like any other
        raise InvalidInputError(str(exc)) from exc
    except (ValueError, OSError) as exc:
        # The cause can quote the predicate, and so a person's data. For an outage the handler logs only this message; for
        # anything else it logs a traceback, so the cause is left out.
        raise ServiceUnavailableError(f"the erasure predicate could not be planned on main, so nothing was touched: {type(exc).__name__}") from (
            exc if reads_as_store_outage(exc) else None
        )


def _verify(report: ErasureReport, history: _History, *, first_listing: Mapping[str, _Reference | None] | None, predicate: _Predicate) -> bool:
    """Check every version that is left, and report which still have the subject's data and what keeps them.

    Branches are listed again, because one created meanwhile can have the data too.

    Returns:
        Whether everything left is kept only by the refs in `pinned_by`.
    """
    branches = first_listing or {}
    relisted = _branches(history.cold)
    current = branches if relisted is None else relisted
    history.refs = [None, *sorted({*branches, *current})]
    found = _versions_still_matching(history, history.refs, predicate)
    found.relist_failed = relisted is None
    found.late = sorted(set(current) - set(branches)) if first_listing is not None else []
    report.residual_versions = found.residual
    forks = {name: fork for name, fork in current.items() if fork is not None}
    listed_tags = _tags(history.cold)
    found.tags_unlisted = listed_tags is None
    tags = listed_tags or {}
    report.surfaces.extend(
        SurfaceResult(surface=f"dangling:{name}", outcome="dangling", detail=_dangling_detail(_holders(_parse(name), history, forks, tags=tags)))
        for name in found.dangling
    )
    account = _account(residual=found.residual, hidden=found.hidden, indexed=found.indexed, history=history, forks=forks, tags=tags)
    account.unforked = sorted(name for name, fork in current.items() if fork is None) if found.residual else []
    report.pinned_by, report.held_by_retention = account.pins, account.held_by_retention
    if found.residual or found.unlisted or found.relist_failed or found.tags_unlisted:
        log.warning("erasure_incomplete", extra={"table": report.table, "versions": found.residual, "unlisted": found.unlisted})
        report.surfaces.append(SurfaceResult(surface="verify", outcome="failed", detail=_verify_detail(found, account)))
    else:
        report.surfaces.append(SurfaceResult(surface="verify", outcome="clean"))
    return not (found.unlisted or found.relist_failed or found.tags_unlisted or account.unsettled)


class _Verification(BaseModel):
    """What the final check found. Versions are named `<ref>@<version>`."""

    #: Every version that counts as having the subject's data. The next three fields are parts of it.
    residual: list[str] = Field(default_factory=list)
    unreadable: list[str] = Field(default_factory=list)
    #: Those where the rows are deleted but still in the data files.
    hidden: list[str] = Field(default_factory=list)
    #: Those where only an index can still have the subject's keys.
    indexed: list[str] = Field(default_factory=list)
    #: Versions with missing data files that do not have the subject's data.
    dangling: list[str] = Field(default_factory=list)
    #: Refs whose versions could not be listed.
    unlisted: list[str] = Field(default_factory=list)
    #: Whether the second listing of the branches failed.
    relist_failed: bool = False
    #: Whether listing the tags failed.
    tags_unlisted: bool = False
    #: Branches that were created during the verification.
    late: list[str] = Field(default_factory=list)


_DANGLING_DETAIL = (
    "listed but unreadable: data files it names are gone from storage; no fragment that still reads holds the subject, "
    "and every other fragment's data files are gone"
)


def _dangling_detail(held: _Holders) -> str:
    keepers = [*(f"branch:{name}" for name in sorted(held.branches)), *(f"tag:{name}" for name in sorted(held.tags))]
    keepers += [f"history:{ref} (not reclaimed)" for ref in sorted(held.unreclaimed)]
    if held.window:
        keepers.append("the retention window")
    if held.unread or not keepers:
        keepers.append("a holder this could not read")
    return (
        f"{_DANGLING_DETAIL}. It stays listed, and a read of it fails, until what keeps it lets go: {keepers} "
        "(a branch by deletion or a rewrite of its head, a tag by deletion)"
    )


class _Verdict(StrEnum):
    ANSWERS = "answers"
    HIDDEN = "hidden"
    INDEXED = "indexed"
    CLEAN = "clean"
    DANGLING = "dangling"
    UNREADABLE = "unreadable"


#: What the job still has to do on a head. The text follows the head's name.
_OWED: Final[frozendict[_Verdict, str]] = frozendict(
    {
        _Verdict.ANSWERS: "still answers the predicate: the job deletes the subject's rows on this ref, by row id",
        _Verdict.UNREADABLE: "could not be read, so whether it holds the subject is unknown: verify again",
        _Verdict.HIDDEN: (
            "holds the subject's rows behind a deletion vector, their bytes still in its data files: the job compacts the fragments "
            "holding them with deletions materialised"
        ),
        _Verdict.INDEXED: (
            "keeps index segments nothing proves free of the subject, and a segment committed since the obligation was recorded is never "
            "proof: the job drops every user index, and rebuilds them once the obligation is released"
        ),
    }
)

_UNJUDGED: Final = "not judged: an earlier step on this ref is still owed"


def _versions_still_matching(history: _History, refs: Sequence[str | None], predicate: _Predicate) -> _Verification:
    """Check every version of the given refs. One that cannot be read counts as having the subject's data."""
    found = _Verification()
    listing = _StorageListing(history.cold)
    for ref in refs:
        try:
            versions = sorted(history.versions(ref))
        except Exception as exc:  # noqa: BLE001
            log.warning("erasure_verify_list_failed", extra={"ref": _label(ref), "error_type": type(exc).__name__})
            found.unlisted.append(_label(ref))
            continue
        for version in versions:
            name = _name((ref, version))
            verdict = _probe((ref, version), history, predicate, listing=listing)
            if verdict is _Verdict.DANGLING:
                found.dangling.append(name)
            elif verdict is not _Verdict.CLEAN:
                found.residual.append(name)
            if verdict is _Verdict.UNREADABLE:
                found.unreadable.append(name)
            if verdict is _Verdict.HIDDEN:
                found.hidden.append(name)
            if verdict is _Verdict.INDEXED:
                found.indexed.append(name)
    return found


def _probe(reference: _Reference, history: _History, predicate: _Predicate, *, listing: _StorageListing) -> _Verdict:
    """Check one version: its data, fragment by fragment if it cannot be read whole, and then its indexes."""
    try:
        handle = history.cold.checkout_version(reference)
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_verify_failed", extra={"reference": _name(reference), "error_type": type(exc).__name__})
        return _Verdict.UNREADABLE
    verdict: _Verdict | None = None
    try:
        if _held(handle, predicate):
            return _Verdict.ANSWERS if _visible(handle, predicate) else _Verdict.HIDDEN
        verdict = _Verdict.CLEAN
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_verify_failed", extra={"reference": _name(reference), "error_type": type(exc).__name__})
    if verdict is None:
        try:
            verdict = _probe_fragments(handle, reference[1], predicate, listing=listing)
        except Exception as exc:  # noqa: BLE001
            log.warning("erasure_verify_fragments_failed", extra={"reference": _name(reference), "error_type": type(exc).__name__})
            return _Verdict.UNREADABLE
        if verdict not in {_Verdict.CLEAN, _Verdict.DANGLING}:
            return verdict
    try:
        unproved = _unproved_segments(handle, history, listing, data_clean=verdict is _Verdict.CLEAN)
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_verify_indices_failed", extra={"reference": _name(reference), "error_type": type(exc).__name__})
        return _Verdict.UNREADABLE
    return _Verdict.INDEXED if unproved else verdict


def _unproved_segments(handle: lance.LanceDataset, history: _History, listing: _StorageListing, *, data_clean: bool) -> list[str]:
    """Return the user index segments of a version that may still have the subject's keys.

    A segment keeps the keys of rows that were deleted later, and a compaction can keep the segment and only change the
    list of fragments it covers (pylance 13.0.0). So clean data says nothing about it, and neither does that list. A
    segment is free of the subject only if

    - it was found so on a clean head before the cleanup (`history.rebuilt`), or
    - a trusted commit built it from the data, over the same fragments that it covers now, all of them are still
      there, and the data of this version is clean, deleted rows included, or
    - none of its files are left. That cannot be seen for a segment outside the table.
    """
    bases = {int(base_id): str(base.path) for base_id, base in handle.base_paths().items()}
    root = str(handle.uri)
    present = {int(fragment.fragment_id) for fragment in handle.get_fragments()}
    unproved: list[str] = []
    for uuid, (base_id, covered) in _segments(handle).items():
        if uuid in history.rebuilt:
            continue
        if base_id is None or _inside(bases.get(int(base_id), ""), root):
            if not listing.holds_index(uuid):
                continue
            if data_clean and (built := history.fresh_build(uuid)) is not None and built == covered and built <= present:
                continue
        unproved.append(uuid)
    return sorted(unproved)


def _probe_fragments(handle: lance.LanceDataset, version: int, predicate: _Predicate, *, listing: _StorageListing) -> _Verdict:
    """Check a version that cannot be read whole by its fragments.

    A fragment that cannot be read is free of the subject only if all of its data files are gone. If one is there, or
    its location is not known, the version is unreadable.
    """
    located = _data_file_locations(handle, version)
    lost = False
    for fragment in handle.get_fragments():
        try:
            if _held(fragment, predicate):
                return _Verdict.ANSWERS if _visible(fragment, predicate) else _Verdict.HIDDEN
            continue
        except Exception as exc:  # noqa: BLE001
            log.info("erasure_verify_fragment_unreadable", extra={"version": version, "error_type": type(exc).__name__})
        if not all(listing.gone(located.get(f"data/{data_file.path}")) for data_file in fragment.data_files()):
            return _Verdict.UNREADABLE
        lost = True
    return _Verdict.DANGLING if lost else _Verdict.CLEAN


def _data_file_locations(handle: lance.LanceDataset, version: int) -> dict[str, str | None]:
    """Map the path of each data file (`data/<file>`) to its full location, or to `None` if two bases have that path."""
    located: dict[str, str | None] = {}
    for row in handle.tracked_files(min_version=version).read_all().to_pylist():
        if row["version"] != version or row["type"] != "data file":
            continue
        location = f"{str(row['base_uri']).rstrip('/')}/{row['path']}"
        located[row["path"]] = location if located.get(row["path"], location) == location else None
    return located


class _StorageListing:
    """The files that the table has in the store. They are listed once, when first needed."""

    def __init__(self, cold: lance.LanceDataset) -> None:
        self._cold = cold
        self._present: set[str] | None = None
        self._bases: set[str] = set()
        self._index_dirs: set[str] = set()

    def holds_index(self, uuid: str) -> bool:
        """Whether a file of this index segment is left, in the table's directory or in any branch's."""
        self._load()
        return uuid in self._index_dirs

    def gone(self, location: str | None) -> bool:
        """Whether a file is certainly gone. False for `None` and for a location outside the table."""
        present = self._load()
        if location is None or not any(location.startswith(f"{base}/") for base in self._bases):
            return False
        return location not in present

    def _load(self) -> set[str]:
        if self._present is None:
            rows = self._cold.all_files().read_all().to_pylist()
            self._bases = {str(row["base_uri"]).rstrip("/") for row in rows}
            self._present = {f"{str(row['base_uri']).rstrip('/')}/{row['path']}" for row in rows}
            self._index_dirs = {part.split("/", 1)[0] for row in rows for part in str(row["path"]).split("_indices/")[1:]}
        return self._present


class _History:
    """The versions of each ref and what they consist of. Everything is read once and kept."""

    def __init__(
        self, cold: lance.LanceDataset, cutoffs: Mapping[str | None, datetime], trusted: Mapping[str, int], *, rebuilt: frozenset[str] = frozenset()
    ) -> None:
        self.cold, self._cutoffs = cold, cutoffs
        #: The argument of `verify` with this name.
        self._trusted = trusted
        #: The index segments that were found free of the subject before the cleanup.
        self.rebuilt = rebuilt
        #: The refs whose commits `fresh_build` reads. Set them before calling it.
        self.refs: list[str | None] = [None]
        self._builds: dict[str, frozenset[int] | None] | None = None
        self._versions: dict[str | None, dict[int, datetime | None]] = {}
        self._files: dict[_Reference, frozenset[str]] = {}

    def fresh_build(self, uuid: str) -> frozenset[int] | None:
        """Return the fragments that a trusted commit built an index segment from.

        `None` for a segment that was merged from others, or whose commit is gone or not trusted.
        """
        if self._builds is None:
            self._builds = {}
            for ref in self.refs:
                for built_uuid, fragments in self._ref_builds(ref):
                    self._builds[built_uuid] = fragments
        return self._builds.get(uuid)

    def _ref_builds(self, ref: str | None) -> Iterator[tuple[str, frozenset[int] | None]]:
        """Yield the segments that the trusted commits of a ref made, oldest first, each with what `fresh_build` returns."""
        head = _head(self.cold, ref)
        horizon = self._trusted.get(_label(ref), -1)
        for version in (version for version in self.versions(ref) if version <= horizon):
            transaction = head.read_transaction(version)
            built = getattr(getattr(transaction, "operation", None), "new_indices", None) or []
            for index in built:
                # A merged segment keeps the older version of the segments it was made from.
                fresh = transaction is not None and int(index.dataset_version) == int(transaction.read_version)
                yield str(index.uuid), frozenset(int(fragment_id) for fragment_id in index.fragment_ids) if fresh else None

    def reclaimed(self, ref: str | None) -> bool:
        """Whether the old versions of a ref were cleaned up."""
        return ref in self._cutoffs

    def versions(self, ref: str | None) -> dict[int, datetime | None]:
        """Map each version of a ref to the time of its commit. What Lance raises for a failed listing passes through."""
        if ref not in self._versions:
            self._versions[ref] = {int(entry["version"]): _instant(entry.get("timestamp")) for entry in _head(self.cold, ref).versions()}
        return self._versions[ref]

    def inside_window(self, reference: _Reference) -> bool:
        """Whether the retention period keeps a version. True if its time is not known. Its ref must be `reclaimed`."""
        stamp = self.versions(reference[0]).get(reference[1])
        return stamp is None or stamp > self._cutoffs[reference[0]]

    def files(self, reference: _Reference) -> frozenset[str]:
        """Return the data files that a version names, whether or not they still exist."""
        if reference not in self._files:
            fragments = self.cold.checkout_version(reference).get_fragments()
            self._files[reference] = frozenset(data_file.path for fragment in fragments for data_file in fragment.data_files())
        return self._files[reference]


class _Holders(BaseModel):
    """What keeps a version after the cleanup, by itself or through a later version that uses its files."""

    tags: set[str] = Field(default_factory=set)
    #: Branches whose newest version uses its files.
    branches: set[str] = Field(default_factory=set)
    #: Whether the retention period keeps it.
    window: bool = False
    #: Refs that were not cleaned up.
    unreclaimed: set[str] = Field(default_factory=set)
    #: Whether something could not be read, so that the other fields may be incomplete.
    unread: bool = False

    def absorb(self, other: _Holders) -> None:
        self.tags |= other.tags
        self.branches |= other.branches
        self.window |= other.window
        self.unreclaimed |= other.unreclaimed
        self.unread |= other.unread


def _holders(
    reference: _Reference, history: _History, forks: Mapping[str, _Reference], *, tags: Mapping[str, _Reference | None], walked: set[_Reference] | None = None
) -> _Holders:
    """Find what keeps a version.

    Besides a tag and the retention period, Lance keeps the version that a branch was created from for as long as a
    version of that branch, or of one created from it at any depth, uses one of its files (pylance 15.0.0). A branch
    created from another version does not count, even if it shares files.

    If the ref was not cleaned up, only that is returned: deleting a tag or a branch would not finish the erasure then.

    Args:
        reference: The version.
        history: The versions of every ref.
        forks: The version that each branch was created from.
        tags: The version of each tag, or `None` where it could not be read.
        walked: The versions already visited, for the recursion.
    """
    walked = set() if walked is None else walked
    walked.add(reference)
    if not history.reclaimed(reference[0]):
        return _Holders(unreclaimed={_label(reference[0])})
    held = _Holders(tags={name for name, named in tags.items() if named == reference})
    try:
        held.window = history.inside_window(reference)
        base = history.files(reference)
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_holders_unread", extra={"reference": _name(reference), "error_type": type(exc).__name__})
        held.unread = True
        return held
    for child in sorted(_with_descendants({name for name, fork in forks.items() if fork == reference}, forks)):
        try:
            retained = history.versions(child)
            standing = [step for step in retained if history.files((child, step)) & base]
        except Exception as exc:  # noqa: BLE001
            log.warning("erasure_holders_unread", extra={"reference": _name(reference), "branch": child, "error_type": type(exc).__name__})
            held.unread = True
            continue
        head = max(retained, default=None)
        for step in standing:
            if step == head:
                held.branches.add(child)
            elif (child, step) not in walked:
                held.absorb(_holders((child, step), history, forks, tags=tags, walked=walked))
    return held


class _Account(BaseModel):
    """What keeps the versions that still have the subject's data."""

    pins: list[Pin] = Field(default_factory=list)
    held_by_retention: list[str] = Field(default_factory=list)
    #: Heads with visible rows of the subject.
    heads: list[str] = Field(default_factory=list)
    #: Heads where the rows are deleted but still in the data files.
    unrewritten_heads: list[str] = Field(default_factory=list)
    #: Heads where only an index can still have the subject's keys.
    unindexed_heads: list[str] = Field(default_factory=list)
    #: Versions kept because a ref was not cleaned up, and those refs.
    unreclaimed: list[str] = Field(default_factory=list)
    unreclaimed_refs: set[str] = Field(default_factory=set)
    #: Versions for which no reason was found.
    unexplained: list[str] = Field(default_factory=list)
    #: Branches whose starting version could not be read.
    unforked: list[str] = Field(default_factory=list)
    #: The tags of clones that read from this table. Only the end of the clone removes them.
    held_by_clones: list[str] = Field(default_factory=list)

    @property
    def unsettled(self) -> bool:
        """Whether releasing `pins` would not be enough."""
        return bool(
            self.heads
            or self.unrewritten_heads
            or self.unindexed_heads
            or self.held_by_retention
            or self.unreclaimed
            or self.unexplained
            or self.unforked
            or self.held_by_clones
        )


def _account(
    *,
    residual: Sequence[str],
    hidden: Collection[str],
    indexed: Collection[str],
    history: _History,
    forks: Mapping[str, _Reference],
    tags: Mapping[str, _Reference | None],
) -> _Account:
    """Find what keeps each residual version, and put the tags and branches to delete in order.

    Lance refuses to delete a branch that has a tag or that another branch was created from (pylance 12.0.0). So a
    branch comes with all of its descendants and their tags: first the tags, then the branches, the deepest first.
    """
    account = _Account()
    named: set[str] = set()
    doomed: set[str] = set()
    for name in residual:
        reference = _parse(name)
        try:
            is_head = reference[1] == max(history.versions(reference[0]))
        except Exception:  # noqa: BLE001 — already reported as `unlisted`
            is_head = False
        if is_head:
            (account.unrewritten_heads if name in hidden else account.unindexed_heads if name in indexed else account.heads).append(name)
            continue
        held = _holders(reference, history, forks, tags=tags)
        named |= held.tags
        doomed |= held.branches
        if held.window:
            account.held_by_retention.append(name)
        if held.unreclaimed:
            account.unreclaimed.append(name)
            account.unreclaimed_refs |= held.unreclaimed
        if held.unread or not (held.window or held.tags or held.branches or held.unreclaimed):
            account.unexplained.append(name)
    # Do not list a branch where the job has not deleted the rows yet: once it has, the branch can stay. It is still listed
    # if a branch above it has to go.
    unreached = {_parse(name)[0] for name in account.heads}
    doomed = _with_descendants(doomed - unreached, forks)
    pinning = {tag: ref for tag, ref in sorted(tags.items()) if ref is not None and (tag in named or ref[0] in doomed)}
    account.held_by_clones = [tag for tag in pinning if tag.startswith(clone_sources.TAG_PREFIX)]
    tag_pins = [Pin(ref=f"tag:{tag}", holds=_name(ref)) for tag, ref in pinning.items() if not tag.startswith(clone_sources.TAG_PREFIX)]
    deepest_first = sorted(doomed, key=lambda branch: (-_depth(branch, forks), branch))
    account.pins = [*tag_pins, *(Pin(ref=f"branch:{branch}", holds=_name(forks[branch])) for branch in deepest_first)]
    return account


def _with_descendants(branches: set[str], forks: Mapping[str, _Reference]) -> set[str]:
    closed, frontier = set(branches), list(branches)
    while frontier:
        parent = frontier.pop()
        children = {name for name, fork in forks.items() if fork[0] == parent} - closed
        closed |= children
        frontier.extend(children)
    return closed


def _verify_detail(found: _Verification, account: _Account) -> str:
    return "; ".join([*_found_detail(found), *_account_detail(account)])


def _found_detail(found: _Verification) -> list[str]:
    """Say what is left."""
    answering = [version for version in found.residual if version not in {*found.unreadable, *found.hidden, *found.indexed}]
    parts = [f"{answering} still answer this predicate"] if answering else []
    if found.hidden:
        parts.append(f"{found.hidden} still hold the subject's rows behind a deletion vector")
    if found.indexed:
        parts.append(f"{found.indexed} keep index segments no fresh build over clean data made, so their keys may hold the subject")
    if found.unreadable:
        parts.append(f"{found.unreadable} could not be read")
    if found.unlisted:
        parts.append(f"the versions of {found.unlisted} could not be listed")
    if found.relist_failed:
        parts.append("the branch list could not be read again, so a branch cut during the verification was not verified")
    if found.tags_unlisted:
        parts.append("the tag list could not be read, so a tag pinning what is left was not named: verify again")
    if found.late:
        parts.append(f"{found.late} appeared during the verification: verify again")
    return parts


def _account_detail(account: _Account) -> list[str]:
    """Say what keeps it, and what has to happen next."""
    parts: list[str] = []
    if account.pins:
        parts.append(f"{[pin.ref for pin in account.pins]} hold the rest, in the order their release deletes them")
    if account.held_by_retention:
        parts.append(f"{account.held_by_retention} are kept by the retention window: verify again once it has passed")
    if account.heads:
        parts.append(f"{account.heads} are heads whose rows still answer: the job deletes them, then verify again")
    if account.unrewritten_heads:
        parts.append(f"{account.unrewritten_heads} are heads whose rewrite did not take the subject's fragments: see their compact surfaces")
    if account.unindexed_heads:
        parts.append(f"{account.unindexed_heads} are heads whose index segments no fresh build over clean data made: see their index surfaces")
    if account.unreclaimed:
        parts.append(f"{account.unreclaimed} remain because the reclaim of {sorted(account.unreclaimed_refs)} did not run: see their history surfaces")
    if account.unexplained:
        parts.append(f"nothing this could read accounts for {account.unexplained}")
    if account.unforked:
        parts.append(f"the fork point of {account.unforked} could not be read, so a ref keeping these may be missing from pinned_by")
    if account.held_by_clones:
        parts.append(f"{account.held_by_clones} {_HELD_BY_A_CLONE}")
    return parts


def _depth(name: str, forks: Mapping[str, _Reference | None]) -> int:
    """Count the branches above a branch. The loop is bounded, so that damaged branch files cannot make it endless."""
    depth, fork = 0, forks.get(name)
    while fork is not None and fork[0] is not None and depth <= len(forks):
        depth, fork = depth + 1, forks.get(fork[0])
    return depth


#: A branch, or `None` for main, and a version of it. Always give `checkout_version` both: each branch counts its own
#: versions, and a number alone means the branch that the dataset is opened on.
type _Reference = tuple[str | None, int]


def _label(ref: str | None) -> str:
    return MAIN_BRANCH if ref is None else ref


def _name(reference: _Reference) -> str:
    branch, version = reference
    return f"{_label(branch)}@{version}"


def _parse(name: str) -> _Reference:
    """Undo `_name`. This is exact, because Lance allows no branch named `main` and no `@` in a name."""
    label, _, version = name.rpartition("@")
    return (None if label == MAIN_BRANCH else label, int(version))


def _instant(stamp: object) -> datetime | None:
    """Convert a time from `versions()` to UTC. pylance returns it in local time without a time zone (12.0.0)."""
    return stamp.astimezone(UTC) if isinstance(stamp, datetime) else None


def _inside(path: str, root: str) -> bool:
    """Whether a base is the table itself or one of its branches."""
    base, table = normalise(path), normalise(root)
    return base == table or base.startswith(f"{table}/tree/")


#: How the names of Lance's own indexes begin. They have no values from the table's columns.
_SYSTEM_INDEX_PREFIX: Final = "__"


def _segments(handle: lance.LanceDataset) -> dict[str, tuple[int | None, frozenset[int]]]:
    """Map the uuid of each user index segment to its base id and the fragments that it covers."""
    return {
        str(segment.uuid): (segment.base_id, frozenset(int(fragment_id) for fragment_id in segment.fragment_ids))
        for index in handle.describe_indices()
        if not str(index.name).startswith(_SYSTEM_INDEX_PREFIX)
        for segment in index.segments
    }


def _record_held(
    report: ErasureReport, dataset: lance.LanceDataset, refs: Sequence[str | None], *, predicate: _Predicate, storage_options: StorageOptions
) -> None:
    """Report the subject's data outside the table's own files, which no step of the erasure deletes.

    - `external_base:<name>`: files that an external blob value points at.
    - `data_base:<name>`: data files in a base outside the table.
    - `mem_wal`: rows written to a MemWAL shard that are not merged into the table yet. Its files are not searched, so
      any file there is reported. Never delete one: the writers use the files to exclude each other.

    Every version is read, with its deleted rows, since the newest one may no longer name the files.
    """
    held: dict[str, set[str]] = {}
    for ref in refs:
        try:
            for surface, locations in _held_on_ref(dataset, ref, predicate):
                held.setdefault(surface, set()).update(locations)
        except Exception as exc:  # noqa: BLE001 — one ref's failure must not hide the others
            log.warning("erasure_bases_unread", extra={"table": report.table, "ref": _label(ref), "error_type": type(exc).__name__})
            detail = "which files outside the table the subject's rows name could not be read"
            report.surfaces.append(SurfaceResult(surface=f"bases:{_label(ref)}", outcome="failed", detail=detail))
    for surface, locations in sorted(held.items()):
        detail = f"{len(locations)} files under this base hold the subject's bytes, and nothing in the erasure rewrites or deletes them: {_some(locations)}"
        report.surfaces.append(SurfaceResult(surface=surface, outcome="held", detail=detail))
    try:
        shards = _mem_wal_objects(store_place(dataset.uri), storage_options)
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_mem_wal_unlisted", extra={"table": report.table, "error_type": type(exc).__name__})
        report.surfaces.append(SurfaceResult(surface="mem_wal", outcome="failed", detail="the table's MemWAL directories could not be listed"))
        return
    if shards:
        detail = (
            f"the MemWAL holds {sum(shards.values())} objects across shards {sorted(shards)}: WAL entries and flushed generations this "
            "erasure neither rewrites nor verifies, so the subject may sit there and reach the base on the next merge"
        )
        report.surfaces.append(SurfaceResult(surface="mem_wal", outcome="held", detail=detail))


def _held_on_ref(dataset: lance.LanceDataset, ref: str | None, predicate: _Predicate) -> Iterator[tuple[str, set[str]]]:
    """Yield what `_held_outside` finds in each version of a ref."""
    for version in sorted(int(entry["version"]) for entry in _head(dataset, ref).versions()):
        yield from _held_outside(dataset.checkout_version((ref, version)), predicate).items()


def _held_outside(handle: lance.LanceDataset, predicate: _Predicate) -> dict[str, set[str]]:
    """Map each surface to the files outside the table that have the subject's data in one version."""
    bases = {int(base_id): base for base_id, base in handle.base_paths().items()}
    root = str(handle.uri)
    held: dict[str, set[str]] = {}
    for fragment in handle.get_fragments():
        foreign = [(bases[file.base_id], file.path) for file in fragment.data_files() if file.base_id is not None]
        foreign = [(base, path) for base, path in foreign if not base.is_dataset_root and not _inside(str(base.path), root)]
        if foreign and _held(fragment, predicate):
            for base, path in foreign:
                held.setdefault(f"data_base:{_base_label(base)}", set()).add(f"{str(base.path).rstrip('/')}/{path}")
    if columns := [field.name for field in handle.schema if holds_blob(field)]:
        # With late materialization, Lance refuses to include deleted rows for a blob inside a list (pylance 13.0.0).
        rows = handle.scanner(
            columns=columns,
            filter=predicate.sql,
            include_deleted_rows=True,
            with_row_id=True,
            use_scalar_index=False,
            late_materialization=False,
            batch_size=rows_a_batch_building(handle, "predicate", [predicate.built], read_bytes=row_width(handle, columns).plain),
        ).to_table()
        for descriptor in _scanned_descriptors(handle, rows, columns):
            if (external := _external_location(descriptor, bases)) is not None:
                held.setdefault(external[0], set()).add(external[1])
    return held


def _scanned_descriptors(handle: lance.LanceDataset, rows: pa.Table, columns: Sequence[str]) -> Iterator[dict[str, object]]:
    for column in columns:
        declared = handle.schema.field(column)
        for value in rows.column(column).to_pylist():
            yield from (descriptor for _, _, descriptor in blob_descriptors(value, declared))


def _external_location(descriptor: dict[str, object], bases: Mapping[int, lance.DatasetBasePath]) -> tuple[str, str] | None:
    """Return the surface and location of an external blob, or `None` for a blob in the table's own files."""
    if descriptor.get("kind") != EXTERNAL_KIND or not descriptor.get("blob_uri"):
        return None
    if base := bases.get(int(cast(int, descriptor.get("blob_id")) or 0)):
        return f"external_base:{_base_label(base)}", f"{str(base.path).rstrip('/')}/{descriptor['blob_uri']}"
    return "external_base:absolute", str(descriptor["blob_uri"])


def _base_label(base: lance.DatasetBasePath) -> str:
    return str(getattr(base, "name", None) or base.path)


def _some(locations: Collection[str], shown: int = 20) -> str:
    listed = sorted(locations)
    return f"{listed[:shown]}" + (f" and {len(listed) - shown} more" if len(listed) > shown else "")


def _mem_wal_objects(root: str, storage_options: StorageOptions) -> dict[str, int]:
    """Count the files of each MemWAL shard, as `<directory>/<shard>`."""
    fs, base = fs_and_base(root, storage_options)
    counts: dict[str, int] = {}
    for directory in fs.get_file_info(pafs.FileSelector(base, allow_not_found=True)):
        if directory.type != pafs.FileType.Directory or not branch_layout.is_mem_wal_dir(directory.base_name):
            continue
        for info in fs.get_file_info(pafs.FileSelector(directory.path, recursive=True, allow_not_found=True)):
            if info.type == pafs.FileType.File:
                shard = f"{directory.base_name}/{info.path[len(directory.path) + 1 :].split('/', 1)[0]}"
                counts[shard] = counts.get(shard, 0) + 1
    return counts


#: Keep this off. An index that was built after the delete has no key for the deleted rows, so a scan through it misses
#: them while they are still in the data files (pylance 13.0.0).
_USE_SCALAR_INDEX: Final = False


def _held(source: lance.LanceDataset | lance.LanceFragment, predicate: _Predicate) -> int:
    """Count the matching rows, including deleted ones that are still in the data files."""
    batch_rows = rows_a_batch_building(source, "predicate", [predicate.built])
    scanner = source.scanner(filter=predicate.sql, include_deleted_rows=True, with_row_id=True, use_scalar_index=_USE_SCALAR_INDEX, batch_size=batch_rows)
    return scanner.count_rows()


def _visible(source: lance.LanceDataset | lance.LanceFragment, predicate: _Predicate) -> int:
    """Count the matching rows that a query returns."""
    batch_rows = rows_a_batch_building(source, "predicate", [predicate.built])
    return source.scanner(filter=predicate.sql, use_scalar_index=_USE_SCALAR_INDEX, batch_size=batch_rows).count_rows()


def _head(dataset: lance.LanceDataset, ref: str | None) -> lance.LanceDataset:
    """Open the newest version of a ref. For main this moves `dataset` itself and returns it."""
    if ref is None:
        dataset.checkout_latest()
        return dataset
    return dataset.checkout_version((ref, None))


def _branches(dataset: lance.LanceDataset) -> dict[str, _Reference | None] | None:
    """Map each branch to the version it was created from, or to `None` if that cannot be read.

    Returns `None` if the branches cannot be listed. Never treat that as a table without branches.
    """
    try:
        listed = dataset.branches.list()
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_branch_list_failed", extra={"error_type": type(exc).__name__})
        return None
    return {str(name): _reference(meta, branch_key="parent_branch", version_key="parent_version") for name, meta in listed.items()}


def _tags(dataset: lance.LanceDataset) -> dict[str, _Reference | None] | None:
    """Map each tag, on any branch, to its version, or to `None` if that cannot be read.

    Returns `None` if the tags cannot be listed. Never treat that as a table without tags.
    """
    try:
        listed = dataset.tags.list()
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_tag_list_failed", extra={"error_type": type(exc).__name__})
        return None
    return {str(name): _reference(meta, branch_key="branch", version_key="version") for name, meta in listed.items()}


def _reference(meta: object, *, branch_key: str, version_key: str) -> _Reference | None:
    """Read the version that the metadata of a branch or tag names, or `None` if it names none."""
    if not isinstance(meta, Mapping):
        return None
    branch, version = meta.get(branch_key), meta.get(version_key)
    if (branch is not None and not isinstance(branch, str)) or not isinstance(version, int):
        return None
    return (recorded_branch(branch), version)


def _answers(dataset: lance.LanceDataset, reference: _Reference, predicate: _Predicate) -> bool | None:
    """Whether a query of a tag's version returns matching rows. `None` if the version cannot be read.

    Rows that were already deleted in that version do not count: whoever set the tag never saw them. Such a tag stays,
    and the report lists it in `pinned_by`.
    """
    try:
        return bool(_visible(dataset.checkout_version(reference), predicate))
    except Exception as exc:  # noqa: BLE001
        log.warning("erasure_tag_probe_failed", extra={"reference": _name(reference), "error_type": type(exc).__name__})
        return None
