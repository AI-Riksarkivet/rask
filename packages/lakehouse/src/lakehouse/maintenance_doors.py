"""The bodies of the catalog's maintenance doors, which the catalog serves and maintenance calls with the same models."""

from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field


#: The most objects one request to a grant door may name. A longer list is refused whole (400).
MAX_OBJECTS_PER_REQUEST: Final = 500


class _DoorRequest(BaseModel):
    """A request body, which refuses a field it does not define."""

    model_config = ConfigDict(extra="forbid")


class TrashRefusalRequest(_DoorRequest):
    """Why maintenance did not act on a trash record this time."""

    reason: str = Field(min_length=1, max_length=2000)


class GhostRevokeRequest(_DoorRequest):
    """Objects that hold grants and that no registry names, each as `kind:id`."""

    objects: list[str] = Field(min_length=1, max_length=MAX_OBJECTS_PER_REQUEST)
    #: How many objects the catalog may end in all, those beneath a named namespace included.
    limit: int = Field(default=MAX_OBJECTS_PER_REQUEST, ge=1, le=MAX_OBJECTS_PER_REQUEST)


class TenancyRebuildRequest(_DoorRequest):
    """The ids of warehouses that lack the edge to their project."""

    warehouses: list[str] = Field(min_length=1, max_length=MAX_OBJECTS_PER_REQUEST)


class LinkRebuildRequest(_DoorRequest):
    """Tables and namespaces that lack the link to their container, each as `table:<uuid>` or `namespace:<uuid>`."""

    objects: list[str] = Field(min_length=1, max_length=MAX_OBJECTS_PER_REQUEST)


class CleanupDisarmed(BaseModel):
    """What turning off the cleanup that runs with a ref's commits did."""

    #: The ref's version afterwards: a new commit that changes only its config, or the version found when no key was set.
    version: int
    #: The `lance.auto_cleanup.*` keys removed.
    disarmed: list[str] = Field(default_factory=list)


class TrashReleaseResponse(BaseModel):
    """What releasing a trash record past its deadline did.

    `tuples_revoked` is how many grants it revoked. `stamped` is false when the record was gone by then, purged or restored
    meanwhile; the grants are revoked either way.
    """

    tuples_revoked: int
    stamped: bool


class TrashEndRequest(_DoorRequest):
    """What ending a trash record announces."""

    #: The object's `table_purged` or `namespace_purged` control event, as maintenance signed it.
    event: dict[str, Any]


class TrashEndResponse(BaseModel):
    """What ending a trash record did.

    `tuples_revoked` is how many grants it revoked. The catalog wrote the request's event with the ending and publishes
    it, unless another request ended the record first and told of it.
    """

    tuples_revoked: int


class TrashRefusalResponse(BaseModel):
    """How many refusals the record now counts, or null when the record was gone."""

    attempts: int | None = None


class CloneEndingEntry(BaseModel):
    """One ended clone whose tags on its source tables are not yet all released."""

    #: The SHA-256 of the clone's decoded location.
    digest: str
    #: The token of the request that recorded the ending, which tells it from others of the same location.
    filing: str
    #: The operation that ended the clone.
    door: str
    filed_at: datetime

    @property
    def id(self) -> str:
        """The ending's address at its door: `<digest>/<filing>`."""
        return f"{self.digest}/{self.filing}"


class CloneEndingsResponse(BaseModel):
    """Every clone's ending not yet finished, oldest first."""

    endings: list[CloneEndingEntry]


class CloneEndingFinishResponse(BaseModel):
    """What finishing one clone's ending did.

    `tags_released` is how many tags on its sources it released. `kept` is true when the clone still stands and keeps them.
    """

    tags_released: int
    kept: bool


class GrantCensusResponse(BaseModel):
    """How many grants each object holds now, by type and id, leaving out the objects the deployment keeps for itself.

    `enabled` is false when authorization is off, and then nothing was counted.
    """

    enabled: bool
    #: `{object_type: {object_id: tuple_count}}`, bookkeeping relations excluded.
    counts_by_type: dict[str, dict[str, int]] = Field(default_factory=dict)
    #: The warehouses that hold their edge to a project, sorted; null when nothing was counted.
    tenanted_warehouses: list[str] | None = None
    #: The containers that the `parent` tuples of each table and namespace name; null when nothing was counted.
    parents: dict[str, list[str]] | None = None
    #: The containers whose `child` tuples name each table and namespace; null when nothing was counted.
    named_by: dict[str, list[str]] | None = None


class GhostRevokeResponse(BaseModel):
    """What was revoked, by object with its tuple count; what was refused, with why; and what the limit left.

    `deferred` names every object left for the next request, sorted.
    """

    revoked: dict[str, int] = Field(default_factory=dict)
    refused: dict[str, str] = Field(default_factory=dict)
    deferred: list[str] = Field(default_factory=list)


class TenancyRebuildResponse(BaseModel):
    """The edges written, each `project:<p> project warehouse:<id>`, and the warehouses whose record justifies none, with why."""

    written: list[str] = Field(default_factory=list)
    unjustified: dict[str, str] = Field(default_factory=dict)


class LinkRebuildResponse(BaseModel):
    """The tuples written for each object, each `<user> <relation> <object>`, and the objects left alone, with why."""

    written: dict[str, list[str]] = Field(default_factory=dict)
    refused: dict[str, str] = Field(default_factory=dict)


__all__ = [
    "MAX_OBJECTS_PER_REQUEST",
    "CleanupDisarmed",
    "CloneEndingEntry",
    "CloneEndingFinishResponse",
    "CloneEndingsResponse",
    "GhostRevokeRequest",
    "GhostRevokeResponse",
    "GrantCensusResponse",
    "LinkRebuildRequest",
    "LinkRebuildResponse",
    "TenancyRebuildRequest",
    "TenancyRebuildResponse",
    "TrashEndRequest",
    "TrashEndResponse",
    "TrashRefusalRequest",
    "TrashRefusalResponse",
    "TrashReleaseResponse",
]
