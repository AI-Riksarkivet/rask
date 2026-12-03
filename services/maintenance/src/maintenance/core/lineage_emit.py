"""Maintenance's run reports: one OpenLineage event per dataset a pass reclaimed or failed on, sent once (#7b).

A maintenance pass expires each Lance dataset's superseded versions; when ``lineage_emit_enabled`` is on it reports
each dataset whose versions it reclaimed as an OpenLineage ``RunEvent`` (output = the dataset,
``operation=expire_versions``) — and each ``maintain:``-FAILED dataset as a ``FAIL`` event with the standard
``errorMessage`` facet (§4 failure visibility; deterministic per-dataset run id as the flood guard) — published on
the bus, on the SAME topic the catalog announces its commits on, so a reader of that topic sees expiry runs (and
failures) beside the writes. The publish goes over this process's own connection to the bus
(``lakehouse.events.bus``), one bounded attempt, and is never tried again (owner, 2026-12-03, ADR 0231): nothing in
the lakehouse reads these reports, the run itself is recorded on ``lance.audit``, and a report the bus does not take
is counted lost and logged.

Self-contained: the maintenance service never imports the catalog (zero cross-service imports — the
mergeability invariant). The only shared code is ``lakehouse.governed.fga_ids`` for the id↔namespace derivation, so the
lineage ``Dataset`` is named as the catalog names the table, and the event carries the table's uuid, which its OpenFGA
object names (ADR 0173 §8, §10).

Two deliberate choices:

* **Versionless.** Expiry is *maintenance*, not a data write, so the event asserts no data version, and with no
  inputs it asserts no derivation: the catalog's provenance records only the commits it judged.
* **Sent once.** A bus outage loses the report, counted and logged; auditing must never fail a maintenance pass.

This layer is **pure** (builders + emitter transports only); the per-pass orchestration that needs the
:class:`~maintenance.services.expiry.DatasetResult` type lives in ``maintenance.services.table_pass`` so ``core``
never imports up into ``services``.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

from lakehouse.events.bus import Bus, publish_event  # noqa: TID251 — a run report is sent once, a registered publish site
from lakehouse.events.cloud_events import lineage_envelope
from lakehouse.events.lineage_events import AUTHOR_FACET, LANCE_FACET, DatasetUuids, with_dataset_uuids
from lakehouse.events.openlineage import (
    ERROR_MESSAGE_FACET_SCHEMA_URL,
    RUN_EVENT_SCHEMA_URL,
    SYMLINKS_FACET,
    author_facet,
    lance_facet,
    run_id_for,
    symlinks_facet,
)
from lakehouse.events.signing import CanonError, SigningKey, attach_signature
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError


log = logging.getLogger(__name__)

#: OpenLineage ``lance`` run-facet operation marker for a maintenance pass: the versions it reclaimed. Distinct from the
#: catalog's write operations (``create_table`` / ``insert`` / ...); the feed records it as a versionless run on the
#: dataset, with no edge, since expiry has no inputs. It names what the run did: maintenance compacts nothing (ADR 0155).
EXPIRE_VERSIONS = "expire_versions"

#: OpenLineage ``producer`` URI — identifies the software that emitted the event (spec-required).
_PRODUCER = "https://github.com/AI-Riksarkivet/rask/tree/main/services/maintenance/src/maintenance/core/lineage_emit.py"

#: Standard ``ErrorMessageRunFacet`` schema URL, shared from ``lakehouse.events.openlineage`` so every FAIL emitter
#: stamps one spec version.
_ERROR_FACET_SCHEMA_URL = ERROR_MESSAGE_FACET_SCHEMA_URL

#: Exception strings embed full s3:// URIs and Rust backtraces — cap the facet message so a failing
#: dataset can't turn every FAIL event into a multi-KB payload (events must stay small JSON).
_ERROR_MESSAGE_MAX_CHARS = 1000

#: The uuids of a dataset whose table and namespace were not resolved: its output names them by name alone.
UNRESOLVED: Final = DatasetUuids()


def classify_retryable(error: str) -> bool | None:
    """Whether a failed pass may succeed when run again, read from the error's text; ``None`` when it says neither.

    The text is the only signal a pass's own operations give. Measured on pylance 14.0.3, 2026-11-26: a compaction that
    lost to a concurrent delete or compaction raises a plain ``OSError``, "Retryable commit conflict for version N:
    This Rewrite transaction was preempted by concurrent transaction Delete at version N. Please retry."; one that lost
    to an overwrite or a restore raises a plain ``OSError``, "Incompatible transaction: This ReserveFragments transaction
    is incompatible with concurrent transaction Overwrite at version N."; ``lance.commit.CommitConflictError`` (an
    ``OSError``) is raised only by ``LanceDataset.commit``, which no pass calls, and carries the same "Incompatible
    transaction" text. A rebasable conflict never reaches Python: two deletes of one fragment from one read version
    both commit. The three outcomes are ``lance_docs/lance/format/table/transaction.md`` § Conflict Resolution:
    Retryable "can be re-executed at the application level", Incompatible "fails with a non-retryable error".

    NEGATED forms are checked FIRST: a bare substring match would stamp a message reading "not retryable" or "retry
    limit exceeded", each a terminal error, ``retryable=true``.
    """
    lowered = error.lower()
    if "incompatible" in lowered:
        return False
    if "non-retryable" in lowered or "not retryable" in lowered or "retries exhausted" in lowered or "retry limit" in lowered:
        return False
    if "conflict" in lowered or "retry" in lowered:
        return True
    return None


def build_maintenance_fail_event(
    *,
    table_id: str,
    namespace: str,
    job_namespace: str,
    location: str | None = None,
    run_id: str,
    event_time: str,
    error: str,
    author: str = "",
    uuids: DatasetUuids = UNRESOLVED,
) -> dict[str, Any]:
    """The FAIL twin of :func:`build_maintenance_event` — a per-dataset maintenance FAILURE (§4).

    Same job identity and the same BARE output (name only — so a reader of the topic sees the failing maintenance next
    to the writes on the same dataset) but
    ``eventType=FAIL`` and the standard ``errorMessage`` run facet carrying why. NO version / schema /
    statistics facets and no inputs — a failed maintenance pass must never fabricate lineage. The
    best-effort ``retryable`` classification rides the facet as a custom extra field (OpenLineage facets admit extra
    fields) only when the heuristic is confident.
    """
    error_facet: dict[str, Any] = {
        "_producer": _PRODUCER,
        "_schemaURL": _ERROR_FACET_SCHEMA_URL,
        "message": error[:_ERROR_MESSAGE_MAX_CHARS],
        "programmingLanguage": "PYTHON",
    }
    retryable = classify_retryable(error)
    if retryable is not None:
        error_facet["retryable"] = retryable
    # Derive from the COMPLETE builder rather than duplicating the envelope: the two events MUST share the
    # job identity + bare-output key or a dataset's failures and successes split across different jobs and
    # datasets in any reader's graph — building on one core makes that drift impossible.
    event = build_maintenance_event(
        table_id=table_id,
        namespace=namespace,
        job_namespace=job_namespace,
        location=location,
        run_id=run_id,
        event_time=event_time,
        # A FAILURE especially must be attributable: an unattributed failure is the one a person is
        # most likely to have to chase, and the COMPLETE twin carrying a signature while the FAIL did
        # not would be the more misleading of the two states.
        author=author,
        uuids=uuids,
    )
    event["eventType"] = "FAIL"
    event["run"]["facets"]["errorMessage"] = error_facet
    return event


def build_maintenance_event(
    *,
    table_id: str,
    namespace: str,
    job_namespace: str,
    location: str | None = None,
    run_id: str,
    event_time: str,
    author: str = "",
    uuids: DatasetUuids = UNRESOLVED,
) -> dict[str, Any]:
    """Build the OpenLineage ``RunEvent`` (wire JSON) for one dataset's expiry pass.

    Input-less and versionless: a maintenance pass produces no new logical data and derives from nothing, so the
    report names the run next to the data writes and declares no input. ``run_id`` / ``event_time`` are injected so the
    builder is pure and deterministically testable.

    ``author`` IS THE SERVICE'S OWN IDENTITY, NEVER A PERSON'S. A maintenance pass is nobody's request; signing it as
    the service is the only claim this emitter is entitled to make, and it is the claim a verifier binds its signature
    to. Measured on the deployed estate 2026-09-08: 664 of 5 644 recorded runs carried no author, 518 of them from here.

    EMPTY MEANS ABSENT, and that asymmetry is deliberate. An unconfigured identity emits NO author facet rather than a
    placeholder: a producer-supplied author is unverified, and anonymous beats misattributed. A fabricated subject
    would be worse than none — a verifier would accept it.

    ``uuids`` name the output's table and namespace in its ``rask_lance`` facet (ADR 0173 §10): a rename keeps a table's
    uuid and changes its name, so a reader keys the pass on the table it reclaimed, not on whatever holds the name later.

    ``namespace`` is the catalog's dataset namespace, the one the catalog names the table under, so a graph backend holds
    the pass on the catalog's dataset ([[LH-553]]); ``location`` is the dataset the pass opened, named in the output's
    ``symlinks`` facet as the catalog names it.
    """
    facets: dict[str, Any] = {LANCE_FACET: lance_facet(_PRODUCER, operation=EXPIRE_VERSIONS)}
    if author:
        facets[AUTHOR_FACET] = author_facet(_PRODUCER, author)
    return {
        "eventType": "COMPLETE",
        "eventTime": event_time,
        "producer": _PRODUCER,
        "schemaURL": RUN_EVENT_SCHEMA_URL,
        "run": {"runId": run_id, "facets": facets},
        # Per-table job identity (like the catalog write emitter) — else every dataset's expiry lumps into one job
        # whose output set spans the whole lakehouse.
        "job": {"namespace": job_namespace, "name": f"{EXPIRE_VERSIONS}.{table_id}"},
        "inputs": [],
        "outputs": [with_dataset_uuids(_output(namespace, table_id, location), uuids, producer=_PRODUCER)],
    }


def _output(namespace: str, table_id: str, location: str | None) -> dict[str, Any]:
    """The pass's output: the table under the catalog's dataset namespace, with its location's symlink when it is known."""
    output: dict[str, Any] = {"namespace": namespace, "name": table_id}
    if location:
        output["facets"] = {SYMLINKS_FACET: symlinks_facet(_PRODUCER, location=location)}
    return output


@runtime_checkable
class MaintenanceEmitter(Protocol):
    """Emits expiry maintenance events (success + failure) on the commit topic, each sent once."""

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None: ...

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None: ...


class NoopEmitter:
    """The emitter used when run reports are disabled (or unwired) — does nothing."""

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        return None

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        return None


class BusMaintenanceEmitter:
    """Publishes maintenance events on the bus, NATS JetStream, over this process's own connection (the production path).

    One bounded publish per event (`lakehouse.events.bus.publish_event`): the stream's acknowledgement is the delivery, and
    an event it did not acknowledge is lost, counted on `maintenance.lineage_emit.failed` and logged with its traceback.
    Each event rides the envelope derived from it (`lakehouse.events.cloud_events.lineage_envelope`), with the publish's
    trace context. A bus outage never fails a maintenance pass.
    """

    def __init__(
        self,
        bus: Bus,
        *,
        topic: str,
        job_namespace: str,
        timeout_seconds: float,
        dataset_namespace: str,
        author: str = "",
        signing: SigningKeyHolder[SigningKey] | None = None,
    ) -> None:
        if signing is not None and signing.identity != author:
            raise ValueError(
                f"this service signs as {signing.identity!r} but stamps {author!r} as its author: a verifier refuses a signer that is not its event's author"
            )
        self._bus = bus
        #: The twin of the catalog's `catalog.lineage_emit.failed`, without its rows: a report is sent once, so every one
        #: counted here is lost, and a log line alone reaches no alert.
        self._undelivered = Undelivered(
            "maintenance",
            "lineage",
            description="Run reports of a maintenance pass that did not reach the bus and are lost, by `reason`: `unsigned` "
            "(no signing key, or no canonical form) or `publish` (the bus refused or did not answer). The pass itself "
            "completed and is recorded on the audit trail.",
        )
        #: This service's OWN signing key ([[LH-064]]). None is a service with no store to sign from, which emits
        #: unsigned as it always did. A holder without a key emits nothing at all, never an unsigned event.
        self._signing = signing
        #: The service's OWN identity, stamped on every event it emits — the same string it presents at
        #: the catalog's service door, so the two stores agree about who did the work.
        self._author = author
        self._topic = topic
        self._job_namespace = job_namespace
        self._dataset_namespace = dataset_namespace
        self._timeout_seconds = timeout_seconds

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        # A FRESH id ON PURPOSE: each tick that reclaims versions is a distinct successful run (§4 decided —
        # do NOT make COMPLETE deterministic; only the FAIL path below needs the flood guard). Time-ordered (UUIDv7), as
        # the OpenLineage client mints a run id.
        event = build_maintenance_event(
            table_id=table_id,
            namespace=self._dataset_namespace,
            location=location,
            job_namespace=self._job_namespace,
            run_id=str(uuid.uuid7()),
            event_time=datetime.now(UTC).isoformat(),
            author=self._author,
            uuids=uuids,
        )
        await self._publish(event, table_id)

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        # DETERMINISTIC run id — the flood guard: a failed pass is tried again every `retrySeconds`, so a persistently
        # failing dataset would otherwise mint a fresh run per try. One id per dataset gives a reader keying a terminal
        # state by run (`<run_id>@FAIL`) one record of the failure however often it is tried again.
        event = build_maintenance_fail_event(
            table_id=table_id,
            namespace=self._dataset_namespace,
            location=location,
            job_namespace=self._job_namespace,
            run_id=run_id_for(f"{EXPIRE_VERSIONS}-fail-{table_id}"),
            event_time=datetime.now(UTC).isoformat(),
            error=error,
            author=self._author,
            uuids=uuids,
        )
        await self._publish(event, table_id)

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as it goes on the wire: signed as this service, or unchanged when it does not sign.

        ONE SIGNING POINT for the whole service, because every lineage event it emits passes here. Signing in the
        builders instead would need it in each of them and in every one added later, and a builder that forgot would
        emit something indistinguishable from a signed event until someone checked. The identity is the one this
        emitter stamps as `author`, so a verifier's signer-equals-author binding holds by construction.

        Raises:
            SigningKeyUnavailableError: this service signs and has no key.
            CanonError: the event has no canonical form.
        """
        if self._signing is None:
            return event
        return attach_signature(event, key=self._signing.key(), identity=self._signing.identity)

    async def _publish(self, event: dict[str, Any], table_id: str) -> None:
        try:
            # SIGNED INSIDE THE TRY: an emit is best-effort, so a signature that cannot be made is a withheld event,
            # logged, and never a failed pass.
            event = self._signed(event)
            # ONE BOUNDED PUBLISH, never tried again: a bus that does not answer cannot stall maintenance, and nothing
            # in the lakehouse reads the report, so keeping it for a later try would hold a guarantee no reader uses.
            await publish_event(self._bus, lineage_envelope(event), topic=self._topic, timeout_seconds=self._timeout_seconds)
        except (SigningKeyUnavailableError, CanonError) as exc:
            self._undelivered.withheld("unsigned")
            log.warning("maintenance_event_withheld_unsigned", extra={"table": table_id, "error": str(exc)})
        except Exception as exc:
            # Best-effort after a committed pass: any failure is a lost report, counted and logged with its traceback,
            # and never a failed pass.
            self._undelivered.unpublished()
            log.warning("maintenance_publish_failed", extra={"table": table_id, "error": str(exc)}, exc_info=exc)


def make_emitter(
    *,
    enabled: bool,
    bus: Bus | None,
    topic: str,
    job_namespace: str,
    dataset_namespace: str,
    timeout_seconds: float = 5.0,
    author: str = "",
    signing: SigningKeyHolder[SigningKey] | None = None,
) -> MaintenanceEmitter:
    """Select the emitter: a publisher on the bus when enabled and the process holds a connection to it, else a no-op
    (never silently publish nowhere — a half-configured transport stays a no-op rather than pretending to emit)."""
    if enabled and bus is not None:
        return BusMaintenanceEmitter(
            bus,
            topic=topic,
            job_namespace=job_namespace,
            dataset_namespace=dataset_namespace,
            timeout_seconds=timeout_seconds,
            author=author,
            signing=signing,
        )
    return NoopEmitter()
