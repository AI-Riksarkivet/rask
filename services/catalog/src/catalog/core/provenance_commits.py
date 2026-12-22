"""A commit as the catalog keeps its provenance (ADR 0231)."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from catalog.core.run_context import MAX_INPUTS


__all__ = ["Commit", "CommitInput"]


class CommitInput(BaseModel):
    """One table a commit declared it read, at the version and on the branch it read."""

    model_config = ConfigDict(frozen=True)

    uuid: UUID
    #: The name the commit gave it, answered for a table that is gone.
    name: str
    version: int = Field(ge=0)
    #: `None` for main.
    branch: str | None = None


class Commit(BaseModel):
    """One commit the catalog announces, with its author, its run and the tables it declared it read."""

    model_config = ConfigDict(frozen=True)

    table_uuid: UUID
    #: The table's canonical id when it committed.
    name: str
    #: `None` when the commit did not say where the table lives.
    location: str | None = None
    #: `None` for main.
    ref: str | None = None
    #: Which creation of the branch `ref` this is: a branch created again under its name numbers its versions again.
    incarnation: str | None = None
    version: int = Field(ge=0)
    operation: str
    author: str | None = None
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None
    committed_at: datetime
    #: The id of the commit's announcement, once that is sealed.
    event_id: str | None = None
    inputs: list[CommitInput] = Field(default_factory=list, max_length=MAX_INPUTS)
