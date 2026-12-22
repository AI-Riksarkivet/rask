"""Asks the catalog to finish the ends of registered clones that their doors left unfinished, once per audit.

A clone's tags on its source tables keep those tables from being destroyed, so an ending left unfinished blocks their
drop. The catalog releases the tags itself; maintenance writes nothing under a source's `_refs/tags`.
"""

import logging

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from maintenance.core.config import MaintenanceCatalogDoor
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned, VendUndecided, finish_clone_ending, list_clone_endings


log = logging.getLogger(__name__)


class CloneEndingsReport(BaseModel):
    """What the catalog answered for each ending one audit asked about."""

    finished: list[str] = Field(default_factory=list)
    #: Endings dropped because their clone stands again.
    kept: list[str] = Field(default_factory=list)
    #: Each refused ending with the reason; the next audit asks again.
    refused: dict[str, str] = Field(default_factory=dict)
    #: Why no ending was listed, when the listing itself failed.
    reason: str | None = None


async def finish_clone_endings(settings: MaintenanceCatalogDoor) -> CloneEndingsReport:
    """Ask the catalog to finish every clone ending it lists. A refusal is reported and never raised."""
    report = CloneEndingsReport()
    try:
        endings = await run_in_threadpool(list_clone_endings, settings)
    except (MaintenanceDenied, VendUndecided) as exc:
        report.reason = str(exc)
        log.warning("clone_endings_unlisted", extra={"reason": report.reason})
        return report
    for ending in endings:
        try:
            finished = await run_in_threadpool(finish_clone_ending, ending, settings)
        except TableNotGoverned:
            continue
        except (MaintenanceDenied, VendUndecided) as exc:
            report.refused[ending.id] = str(exc)
            continue
        (report.kept if finished.kept else report.finished).append(ending.id)
    if report.finished or report.kept or report.refused:
        log.warning("clone_endings_result", extra=report.model_dump(mode="json"))
    return report
