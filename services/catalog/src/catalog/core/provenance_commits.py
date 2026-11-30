"""A commit as the catalog keeps its provenance (ADR 0231): built from the same fields its announcement is built from, and
written with the event the commit owes (`catalog.services.provenance`)."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from catalog.core.run_context import MAX_INPUTS


__all__ = ["Commit", "CommitInput"]


class CommitInput(BaseModel):
    """One table a commit declared it read, at the version and on the branch it read."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    #: The name the commit named it by, which a table that no longer stands is answered by.
    name: str
    version: int = Field(ge=0)
    #: ``None`` for main.
    branch: str | None = None


class Commit(BaseModel):
    """One commit the catalog announces: the table, ref and version it wrote, the operation, author and run behind it,
    and each table it declared it read."""

    model_config = ConfigDict(frozen=True)

    table_uuid: UUID
    #: The table's canonical id when it committed.
    name: str
    #: Where the table lives, whose claim names it now; ``None`` when the commit did not say.
    location: str | None = None
    #: ``None`` for main.
    ref: str | None = None
    #: The incarnation of ``ref``: a branch created again under its name numbers its versions again.
    incarnation: str | None = None
    version: int = Field(ge=0)
    operation: str
    author: str | None = None
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None
    committed_at: datetime
    #: The id of the event the commit owes, set once its envelope is sealed.
    event_id: str | None = None
    inputs: list[CommitInput] = Field(default_factory=list, max_length=MAX_INPUTS)
