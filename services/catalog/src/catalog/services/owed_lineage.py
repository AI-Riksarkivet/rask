"""The catalog's lineage emitter: every write it announces is a row it owes the bus (ADR 0230 §7, ADR 0231).

A data commit is Lance's own, made on the object store (ADR 0230 §3), so its announcement cannot share the commit's
transaction. It is written right after the commit, signed as the catalog for the caller it authenticated, as a row of
``rask.events_owed`` in a transaction of its own; the door then publishes what the row holds and marks it sent
(`catalog.services.owed_publisher.OwedPublisher`), and a publish the bus did not take leaves the row owed for the catalog's
relay (`catalog.api.events_relay`), which verifies it as the catalog's own before it sends it. A process that dies between
the commit and the row loses the announcement, and the commit reconcile announces that version from the table's log
(`catalog.api.commit_reconcile`, [[LH-497]]) by the state of the row of its id: a versioned announcement's run id is
derived from its commit, so the reconcile's event and the door's are one id and one row.

Nothing here fails the write: with no row writable (the database away, a request past its deadline) the event is
published once and counted under ``no_row``, and an event the catalog sends unsigned by design (one naming no author,
while it signs) is published once and written as no row, since the relay delivers only what verifies as the catalog's own.
"""

import logging
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.core.commit_ids import CommitIds
from catalog.core.lineage_emit import BaseLineageEmitter, LineageEmitter, NoopEmitter, ProjectResolver, UnsignedMarkerError
from catalog.core.provenance_commits import Commit
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_publisher import Delivery, OwedPublisher, owed_body, said
from lakehouse.events.cloud_events import CloudEvent, lineage_envelope
from lakehouse.events.signing import CanonError, SigningKey, attach_signature, author_of
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError


__all__ = ["BusEmitter", "LineageWiring", "make_emitter"]

log = logging.getLogger(__name__)


class LineageWiring(BaseModel):
    """What the catalog's lineage emitter names and signs every event with, built once in the lifespan.

    Attributes:
        job_namespace: The job namespace every event names, the catalog's own.
        dataset_namespace: The catalog's endpoint, every dataset's namespace ([[LH-553]]).
        project_resolver: The tenant a warehouse belongs to, ``rask_lance.project`` ([[LH-593]]).
        catalog_impl: The Lance Namespace implementation, for the standard ``catalog`` facet ([[LIN-002]]).
        warehouse_uri: Where the data the catalog governs lives, for the same facet.
        signing: This catalog's own signing key ([[LH-064]]), or ``None`` for a catalog with no store to sign from, which
            announces unsigned; a holder without its key announces nothing at all, never an unsigned event.
        unannounced: Whether a write of an operation under a parent namespace goes unannounced (the provenance namespace's
            own rows, `catalog.services.provenance_namespace`).
        commit_ids: The key a versioned announcement's run id is derived under (`catalog.core.commit_ids`).
    """

    # The callables and the holder are live collaborators, shared as the very objects the lifespan holds.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    job_namespace: str
    dataset_namespace: str
    project_resolver: SkipValidation[ProjectResolver] | None = None
    catalog_impl: str = ""
    warehouse_uri: str = ""
    signing: SkipValidation[SigningKeyHolder[SigningKey]] | None = None
    unannounced: SkipValidation[Callable[[str, str], bool]] | None = None
    commit_ids: SkipValidation[CommitIds] | None = None


class BusEmitter(BaseLineageEmitter):
    """Announces each catalog write as a row it owes the bus, published over this process's own connection.

    Each event rides the envelope derived from it (`lakehouse.events.cloud_events.lineage_envelope`), carrying the trace
    of the request that made it (ADR 0209), and goes out under that envelope's id. The bus says which of its users
    published an event and not which person the producer wrote it for, so the ``author`` stamped inside is a claim until
    the event is signed. A catalog holding a signing key signs each authored event as itself (:meth:`_signed`), and where
    signing is enforced the subscriber admits an event only when that signature verifies against the keys the catalog
    publishes.

    Args:
        publisher: The process's one publisher of the rows the catalog owes.
        wiring: What every event is named and signed with.
    """

    def __init__(self, publisher: OwedPublisher, wiring: LineageWiring) -> None:
        self._publisher = publisher
        self._job_namespace = wiring.job_namespace
        self._dataset_namespace = wiring.dataset_namespace
        self._project_resolver = wiring.project_resolver
        self._catalog_impl = wiring.catalog_impl
        self._warehouse_uri = wiring.warehouse_uri
        self._unannounced = wiring.unannounced
        self._commit_ids = wiring.commit_ids
        self._signing = wiring.signing
        self._undelivered = publisher.lineage_undelivered

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as it goes on the wire: signed by this catalog, or unchanged when it does not sign.

        THE AUTHOR DECIDES THE SHAPE. A catalog event is authored by the signed-in PERSON, and this
        service holds no credential of theirs — so it signs as ITSELF and DECLARES the subject it is
        acting for. That is an attestation ("the catalog authenticated this person and says so"), not
        a claim that the person signed; only their own credential could make the second. A RunEvent and a
        DatasetEvent are signed alike: the author rides the dataset's facets on the second shape.

        AN UNAUTHORED EVENT IS LEFT UNSIGNED, and this is the leg that would be easy to get backwards: a verifier
        refuses a signer that is not its event's author, so a signature on an event with none could never verify.
        The catalog stamps no author when it authenticated nobody, and that estate does not enforce signatures.
        The key is asked for first, so a signer without one emits nothing, whatever the event.

        Raises:
            SigningKeyUnavailableError: this catalog signs and has no key.
            CanonError: the event has no canonical form.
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
        """Whether this catalog signs and leaves ``event`` unsigned (it names no author): a row holding it could never
        prove it the catalog's, so the relay would refuse it."""
        return self._signing is not None and author_of(event) is None

    def _sealed(self, event: dict[str, Any]) -> CloudEvent:
        """``event`` signed and in the envelope the bus carries it in, under the current trace, raising what
        :meth:`_signed` raises.

        Raises:
            UnsignedMarkerError: This catalog signs and the event names no author, so :meth:`_signed` leaves it unsigned:
                a row holding it could never prove it the catalog's, so it is not sealed for one.
        """
        if self._unsigned_by_design(event):
            raise UnsignedMarkerError("the catalog signs, and an event naming no author goes out unsigned, so it is not sealed for a row")
        return lineage_envelope(self._signed(event)).under_current_trace()

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str, commit: Commit | None) -> None:
        # EVERYTHING BUILT INSIDE THE TRY: this runs AFTER the Lance write committed, so an event that cannot be signed or
        # enveloped is a lost announcement, counted and logged, and never a failed request.
        try:
            signed = self._signed(event)
            envelope = lineage_envelope(signed).under_current_trace()
            owed = OwedEvent(event_id=envelope.id, topic="lineage", body=owed_body(envelope))
        except (SigningKeyUnavailableError, CanonError) as exc:
            self._undelivered.withheld("unsigned")
            log.warning("lineage_emit_withheld_unsigned", extra={"operation": operation, "table": table_id, "error": said(exc)})
            return
        except Exception as exc:  # noqa: BLE001 — after the commit: an event it cannot envelope is withheld, never raised
            self._undelivered.withheld("unbuilt")
            log.error("lineage_emit_unbuilt", extra={"operation": operation, "table": table_id, "error": said(exc)}, exc_info=exc)
            return
        # The commit's provenance is written with its event, under the event's id (ADR 0231).
        recorded = commit.model_copy(update={"event_id": envelope.id}) if commit is not None else None
        delivery = await (self._publisher.direct(owed, recorded) if self._unsigned_by_design(event) else self._publisher.owe(owed, recorded))
        self._count(delivery, operation=operation, table_id=table_id)

    def _count(self, delivery: Delivery, *, operation: str, table_id: str) -> None:
        """Count and log what kept an announcement from the bus or from a row when it was announced."""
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
    """The catalog's lineage emitter: the emitter of rows owed over ``publisher``, or the no-op when emission is off or
    the process is named no bus (``publisher`` is ``None``)."""
    if not enabled or publisher is None:
        return NoopEmitter()
    return BusEmitter(publisher, wiring)
