"""Reports a maintenance pass as an OpenLineage event: `COMPLETE` when it expired versions, `FAIL` when it failed.

Maintenance publishes nothing itself. It signs each report and writes it as a row of `rask.events_owed`, and the catalog's
relay verifies and publishes it on the topic the catalog announces commits on. A report that no row holds is counted
lost and logged; it never fails the pass.
"""

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

from lakehouse.database import Database
from lakehouse.events.cloud_events import lineage_envelope
from lakehouse.events.lineage_events import AUTHOR_FACET, LANCE_FACET, DatasetUuids
from lakehouse.events.openlineage import (
    RUN_EVENT_SCHEMA_URL,
    SYMLINKS_FACET,
    author_facet,
    dataset_lance_facet,
    error_message_facet,
    facet_bag,
    lance_facet,
    run_id_for,
    symlinks_facet,
    wire,
)
from lakehouse.events.openlineage_models import BaseFacet, ErrorMessageRunFacet, Job, OutputDataset, Run, RunEvent
from lakehouse.events.owed_rows import owe_event
from lakehouse.events.signing import CanonError, SigningKey, attach_signature
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError


log = logging.getLogger(__name__)

#: The operation every report names in its `lance` run facet.
EXPIRE_VERSIONS = "expire_versions"

#: OpenLineage requires a producer URI.
_PRODUCER = "urn:rask:maintenance"

#: Lance's error texts carry whole URIs and Rust backtraces.
_ERROR_MESSAGE_MAX_CHARS = 1000

UNRESOLVED: Final = DatasetUuids()


def classify_retryable(error: str) -> bool | None:
    """Whether a failed pass may succeed when run again, read from the error's text, or `None` when it does not say.

    pylance 14.0.3 raises a plain `OSError` for a lost commit, so only the text tells "Retryable commit conflict" (run it
    again) from "Incompatible transaction" (do not). The negated forms are checked first: "not retryable" and "retry
    limit exceeded" both contain "retry".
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
    """The `FAIL` event of one dataset's failed pass, as wire JSON.

    It names the same job and output as the `COMPLETE` event, so a reader finds both on one dataset. The error's text is cut
    to `_ERROR_MESSAGE_MAX_CHARS`, and `retryable` is set only when `classify_retryable` can tell.
    """
    return wire(
        _maintenance_event(
            table_id=table_id,
            namespace=namespace,
            job_namespace=job_namespace,
            location=location,
            run_id=run_id,
            event_time=event_time,
            author=author,
            uuids=uuids,
            failure=error_message_facet(_PRODUCER, error[:_ERROR_MESSAGE_MAX_CHARS], retryable=classify_retryable(error)),
        )
    )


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
    """The `COMPLETE` event of one dataset's expiry pass, as wire JSON.

    It names no input and no data version, since expiry writes no data.

    Args:
        table_id: The catalog's id of the table.
        namespace: The dataset namespace the catalog names the table under.
        job_namespace: The namespace of the reporting job.
        location: The URI the pass opened, for the output's `symlinks` facet.
        run_id: The run's id.
        event_time: When the pass ended, in ISO 8601.
        author: This service's own identity, never a person's. Empty emits no author facet.
        uuids: The table's and its namespace's uuids. A rename keeps them, so a reader keys the run on them.
    """
    return wire(
        _maintenance_event(
            table_id=table_id,
            namespace=namespace,
            job_namespace=job_namespace,
            location=location,
            run_id=run_id,
            event_time=event_time,
            author=author,
            uuids=uuids,
        )
    )


def _maintenance_event(
    *,
    table_id: str,
    namespace: str,
    job_namespace: str,
    location: str | None,
    run_id: str,
    event_time: str,
    author: str,
    uuids: DatasetUuids,
    failure: ErrorMessageRunFacet | None = None,
) -> RunEvent:
    """One dataset's pass as a `RunEvent`: `FAIL` when `failure` is given, else `COMPLETE`."""
    facets: dict[str, BaseFacet | None] = {
        LANCE_FACET: lance_facet(_PRODUCER, operation=EXPIRE_VERSIONS),
        AUTHOR_FACET: author_facet(_PRODUCER, author) if author else None,
        "errorMessage": failure,
    }
    output = facet_bag({SYMLINKS_FACET: symlinks_facet(_PRODUCER, location=location) if location else None, LANCE_FACET: dataset_lance_facet(_PRODUCER, uuids)})
    return RunEvent(
        event_type="COMPLETE" if failure is None else "FAIL",
        event_time=event_time,
        producer=_PRODUCER,
        schema_url=RUN_EVENT_SCHEMA_URL,
        run=Run(run_id=run_id, facets=facet_bag(facets)),
        # One job per table: a shared job would list every table of the estate as its output.
        job=Job(namespace=job_namespace, name=f"{EXPIRE_VERSIONS}.{table_id}"),
        inputs=[],
        outputs=[OutputDataset(namespace=namespace, name=table_id, facets=output or None)],
    )


@runtime_checkable
class MaintenanceEmitter(Protocol):
    """Reports a pass over one dataset. No implementation raises for a report it could not send."""

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None: ...

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None: ...


class NoopEmitter:
    """The emitter of a deployment that turned run reports off."""

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:  # noqa: ARG002
        return None

    async def emit_maintenance_failed(
        self,
        *,
        table_id: str,  # noqa: ARG002
        error: str,  # noqa: ARG002
        location: str | None = None,  # noqa: ARG002
        uuids: DatasetUuids = UNRESOLVED,  # noqa: ARG002
    ) -> None:
        return None


class OwedMaintenanceEmitter:
    """Signs each event as this service and writes it as a row the catalog's relay publishes.

    Raises:
        ValueError: `signing` signs as an identity other than `author`; a verifier would refuse every such event.
    """

    def __init__(
        self,
        database: Database,
        *,
        job_namespace: str,
        dataset_namespace: str,
        author: str = "",
        signing: SigningKeyHolder[SigningKey] | None = None,
    ) -> None:
        if signing is not None and signing.identity != author:
            raise ValueError(
                f"this service signs as {signing.identity!r} but stamps {author!r} as its author: a verifier refuses a signer that is not its event's author"
            )
        self._database = database
        self._undelivered = Undelivered(
            "maintenance",
            "lineage",
            description="Run reports of a maintenance pass that were lost, by `reason`: `unsigned` (no signing key, or no "
            "canonical form) or `no_row` (the catalog's database did not take the row). The pass itself completed and is "
            "recorded on the audit trail.",
            publishes=False,
        )
        #: `None` writes events unsigned. A holder that has no key yet writes none at all.
        self._signing = signing
        self._author = author
        self._job_namespace = job_namespace
        self._dataset_namespace = dataset_namespace

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        """Report a pass that expired versions, as a new run each time."""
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
        """Report a failed pass, under one run id per table, so a table that keeps failing stays one failed run."""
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

    def _signed(self, event: Mapping[str, object]) -> Mapping[str, object]:
        """The event signed as this service, or unchanged when it does not sign.

        Raises:
            SigningKeyUnavailableError: This service signs and has no key yet.
            CanonError: The event has no canonical form to sign.
        """
        if self._signing is None:
            return event
        return attach_signature(event, key=self._signing.key(), identity=self._signing.identity)

    async def _publish(self, event: Mapping[str, object], table_id: str) -> None:
        """Sign the event and write its row. One that cannot be signed is withheld, never written unsigned."""
        try:
            event = self._signed(event)
        except (SigningKeyUnavailableError, CanonError) as exc:
            self._undelivered.withheld("unsigned")
            log.warning("maintenance_event_withheld_unsigned", extra={"table": table_id, "error": str(exc)})
            return
        try:
            async with self._database.writing() as session:
                await owe_event(session, lineage_envelope(event), topic="lineage")
        except Exception as exc:
            # A commit that got no answer may still have landed, and the relay then publishes a report counted here as lost.
            self._undelivered.unowed()
            log.warning("maintenance_event_unowed", extra={"table": table_id, "error": str(exc)}, exc_info=exc)


def make_emitter(
    *,
    enabled: bool,
    database: Database,
    job_namespace: str,
    dataset_namespace: str,
    author: str = "",
    signing: SigningKeyHolder[SigningKey] | None = None,
) -> MaintenanceEmitter:
    """The emitter that writes rows on `database` when `enabled`, else one that does nothing."""
    if enabled:
        return OwedMaintenanceEmitter(database, job_namespace=job_namespace, dataset_namespace=dataset_namespace, author=author, signing=signing)
    return NoopEmitter()
