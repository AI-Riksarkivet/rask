"""The catalog's lineage emitter: each write it announces is written as a row of `rask.events_owed`, then published.

Lance commits data on the object store, so the row cannot share the commit's transaction and is written right after it. A
process that dies in between loses the announcement until the commit reconciler makes it again from the table's log, under
the same event id. Nothing here fails the write it announces.
"""

import logging
from typing import Any, Final, override

from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.core.commit_ids import CommitIds
from catalog.core.lineage_emit import BaseLineageEmitter, LineageEmitter, NoopEmitter, ProjectResolver, UnsignedMarkerError
from catalog.core.provenance_commits import Commit
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_publisher import Delivery, OwedPublisher, said
from lakehouse.events.cloud_events import CloudEvent, lineage_envelope
from lakehouse.events.owed_rows import owed_body
from lakehouse.events.signing import CanonError, SigningKey, attach_signature, author_of
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError


__all__ = ["JOB_NAMESPACE", "BusEmitter", "LineageWiring", "make_emitter"]

log = logging.getLogger(__name__)


#: The job namespace the running catalog names on every event of its own.
JOB_NAMESPACE: Final = "lance-catalog"


class LineageWiring(BaseModel):
    """What the catalog's lineage emitter names and signs every event with.

    Attributes:
        job_namespace: The job namespace every event names.
        dataset_namespace: The catalog's endpoint, which is every dataset's namespace.
        project_resolver: Answers the project a warehouse belongs to.
        catalog_impl: The Lance Namespace implementation, for the `catalog` facet.
        warehouse_uri: Where the data the catalog governs lives, for the same facet.
        signing: The catalog's signing key. With `None` events go out unsigned; with a holder whose key is missing nothing
            is announced.
        commit_ids: The key a versioned announcement's run id is derived under.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    job_namespace: str
    dataset_namespace: str
    project_resolver: SkipValidation[ProjectResolver] | None = None
    catalog_impl: str = ""
    warehouse_uri: str = ""
    signing: SkipValidation[SigningKeyHolder[SigningKey]] | None = None
    commit_ids: SkipValidation[CommitIds] | None = None


class BusEmitter(BaseLineageEmitter):
    """Announces each catalog write as a row it owes the bus.

    The bus tells a subscriber which service published an event, not which person it was written for, so the `author` inside
    is only a claim until the event is signed.
    """

    def __init__(self, publisher: OwedPublisher, wiring: LineageWiring) -> None:
        self._publisher = publisher
        self._job_namespace = wiring.job_namespace
        self._dataset_namespace = wiring.dataset_namespace
        self._project_resolver = wiring.project_resolver
        self._catalog_impl = wiring.catalog_impl
        self._warehouse_uri = wiring.warehouse_uri
        self._commit_ids = wiring.commit_ids
        self._signing = wiring.signing
        self._undelivered = publisher.lineage_undelivered

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as it goes on the wire: signed, or unchanged when this catalog does not sign.

        The catalog holds no credential of the event's author, so it signs as itself and declares that it acts for them. An
        event with no author stays unsigned, because a verifier refuses a signature on one.

        Raises:
            SigningKeyUnavailableError: This catalog signs and has no key, whether or not the event names an author.
            CanonError: The event has no canonical form.
        """
        if self._signing is None:
            return event
        key = self._signing.key()
        author = author_of(event)
        if author is None:
            return event
        on_behalf_of = None if author == self._signing.identity else author
        return attach_signature(event, key=key, identity=self._signing.identity, on_behalf_of=on_behalf_of)

    def _unsigned_by_design(self, event: dict[str, Any]) -> bool:
        """Whether this catalog signs but `event` names no author.

        Such an event is never kept as a row: the relay sends only what verifies as the catalog's own, so it would refuse it.
        """
        return self._signing is not None and author_of(event) is None

    @override
    def _sealed(self, event: dict[str, Any]) -> CloudEvent:
        """`event` signed and in its envelope, under the current trace.

        Raises:
            UnsignedMarkerError: This catalog signs and the event names no author, so no row may hold it.
            SigningKeyUnavailableError: This catalog signs and has no key.
            CanonError: The event has no canonical form.
        """
        if self._unsigned_by_design(event):
            raise UnsignedMarkerError("the catalog signs, and an event naming no author goes out unsigned, so it is not sealed for a row")
        return lineage_envelope(self._signed(event)).under_current_trace()

    @override
    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str, commit: Commit | None) -> None:
        # The Lance write has committed, so an event that cannot be built is counted and logged, never a failed request.
        try:
            signed = self._signed(event)
            envelope = lineage_envelope(signed).under_current_trace()
            owed = OwedEvent(event_id=envelope.id, topic="lineage", body=owed_body(envelope))
        except (SigningKeyUnavailableError, CanonError) as exc:
            self._undelivered.withheld("unsigned")
            log.warning("lineage_emit_withheld_unsigned", extra={"operation": operation, "table": table_id, "error": said(exc)})
            return
        except Exception as exc:
            self._undelivered.withheld("unbuilt")
            log.error("lineage_emit_unbuilt", extra={"operation": operation, "table": table_id, "error": said(exc)}, exc_info=exc)
            return
        recorded = commit.model_copy(update={"event_id": envelope.id}) if commit is not None else None
        delivery = await (self._publisher.direct(owed, recorded) if self._unsigned_by_design(event) else self._publisher.owe(owed, recorded))
        self._count(delivery, operation=operation, table_id=table_id)

    def _count(self, delivery: Delivery, *, operation: str, table_id: str) -> None:
        """Count and log an announcement that reached no row or not the bus."""
        if delivery.no_row:
            self._undelivered.unowed()
        if delivery.failure is not None:
            self._undelivered.unpublished(staged=delivery.owing)
            log.warning(
                "lineage_publish_failed",
                extra={"operation": operation, "table": table_id, "error": said(delivery.failure), "staged": delivery.owing},
                exc_info=delivery.failure,
            )


def make_emitter(*, enabled: bool, publisher: OwedPublisher | None, wiring: LineageWiring) -> LineageEmitter:
    """The catalog's lineage emitter, or one that does nothing when emission is off or there is no `publisher`."""
    if not enabled or publisher is None:
        return NoopEmitter()
    return BusEmitter(publisher, wiring)
