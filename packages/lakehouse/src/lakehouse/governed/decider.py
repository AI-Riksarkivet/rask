"""The wire contract of the catalog's decision door ([[LH-442]]).

OpenFGA authenticates its callers and authorizes none of them: any token it admits may call `Write`, `Read`,
`ListObjects` and `WriteAuthorizationModel` as freely as `Check`. So the estate gives the store as few clients as it
has writers of grants: the catalog, maintenance and the chart's bootstrap jobs. A client service that only decides holds
no credential to the store and asks the catalog's decision door instead, so the catalog is the store's only reader for
anyone who does not write grants.

This module is the door's schemas; what the door accepts is the catalog's own rule
(`catalog.api.v1.endpoints.decisions`). The catalog answers a check to any signed-in caller inside its scope
([[LH-563]]): every object for a caller holding `can_decide_access` on the estate root, otherwise what the `decider` it
holds on a project or a warehouse reaches, an object outside the scope answered refused unasked, as an absent one is.
Each other route it answers only to a caller holding that route's decision role on the estate root.

A check names its objects by id, or names tables by name ([[LH-531]]). Every grant is held by a table's uuid (ADR 0173
§8), and a producer's event names its tables only; the catalog is the one resolver of a name, so it resolves each, decides
on the uuid, and answers keyed by the name, with the uuids for a table the subject holds the relation on.
"""

from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


#: Where the catalog serves the decision door; the routes below hang off it.
DECISIONS_PREFIX: Final = "/management/v1/decisions"

#: The most objects one question may name: above it the door answers 400. The door answers a question with one
#: `fga_reads.batch_check`, which the OpenFGA SDK sends as batches of `CLIENT_MAX_BATCH_SIZE` (50) checks, all at once
#: (`fga_reads.batch_check`), so one question costs the store at most twenty batch requests in one wave.
MAX_OBJECTS_PER_QUESTION: Final = 1000


class DecisionCheck(BaseModel):
    """May ``user`` (a principal key, as a caller's ``subject``) hold ``relation`` on each of ``objects``, and on the table
    each of ``tables`` names now (a catalog identifier, its segments joined by `$`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user: str = Field(min_length=1)
    relation: str = Field(min_length=1)
    objects: list[str] = Field(default_factory=list, max_length=MAX_OBJECTS_PER_QUESTION)
    tables: list[str] = Field(default_factory=list, max_length=MAX_OBJECTS_PER_QUESTION)

    @model_validator(mode="after")
    def _asks_within_the_ceiling(self) -> Self:
        if not (0 < len(self.objects) + len(self.tables) <= MAX_OBJECTS_PER_QUESTION):
            raise ValueError(f"a check names between 1 and {MAX_OBJECTS_PER_QUESTION} objects and tables")
        return self


class TableDecision(BaseModel):
    """The answer about one table asked about by name: whether the subject holds the relation on the table the name names
    now, and, only when it does, that table's uuid and its namespace's (ADR 0173 §10), which a name alone cannot carry."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    table_uuid: str | None = None
    namespace_uuid: str | None = None

    @model_validator(mode="after")
    def _uuids_only_when_allowed(self) -> Self:
        if self.allowed != (self.table_uuid is not None) or (self.namespace_uuid is not None and not self.allowed):
            raise ValueError("a table decision carries its table's uuid exactly when it is allowed")
        return self


class DecisionCheckResult(BaseModel):
    """One verdict per object asked about, and one decision per table asked about, keyed by the name it was asked by."""

    model_config = ConfigDict(frozen=True)

    allowed: dict[str, bool] = Field(default_factory=dict)
    tables: dict[str, TableDecision] = Field(default_factory=dict)


class DecisionListUsers(BaseModel):
    """Which ``user`` subjects hold ``relation`` on ``object``, effective access included."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relation: str = Field(min_length=1)
    object: str = Field(min_length=1)


class DecisionListUsersResult(BaseModel):
    """Bare subject ids, sorted, as `fga_reads.list_users` returns them."""

    model_config = ConfigDict(frozen=True)

    users: list[str]


__all__ = [
    "DECISIONS_PREFIX",
    "MAX_OBJECTS_PER_QUESTION",
    "DecisionCheck",
    "DecisionCheckResult",
    "DecisionListUsers",
    "DecisionListUsersResult",
    "TableDecision",
]
