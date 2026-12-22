"""The request and answer schemas of the catalog's decision door.

A service that needs decisions and writes no grants asks this door and holds no OpenFGA credential: OpenFGA lets any token
it admits write tuples and models as freely as it lets it check. Grants are held by a table's uuid, so for a caller that
knows a table only by name the door resolves the name.
"""

from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lakehouse.governed.principal import FGA_USER_MAX_BYTES


#: Where the catalog serves the decision door.
DECISIONS_PREFIX: Final = "/management/v1/decisions"

#: The most objects and tables one question may name; the door answers 400 above it. At the OpenFGA SDK's 50 checks a
#: batch, one question sends the store at most twenty batches, all at once.
MAX_OBJECTS_PER_QUESTION: Final = 1000

#: The longest of each thing a question names, so its audit record, which holds the question whole, is bounded. An object
#: and a relation are held to what OpenFGA v1.18.3 takes of each, a table to what a catalog identifier holds
#: (`catalog.core.identifiers.MAX_IDENTIFIER_BYTES`).
_MAX_OBJECT_LENGTH: Final = 256
_MAX_RELATION_LENGTH: Final = 50
_MAX_TABLE_LENGTH: Final = 2048


class DecisionCheck(BaseModel):
    """Whether `user` holds `relation` on each of `objects`, and on the table each of `tables` names now.

    `user` is a principal key, `<idp-id>~<subject>`. A table is named by its identifier, the segments joined by `$`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    user: str = Field(min_length=1, max_length=FGA_USER_MAX_BYTES)
    relation: str = Field(min_length=1, max_length=_MAX_RELATION_LENGTH)
    objects: list[Annotated[str, Field(max_length=_MAX_OBJECT_LENGTH)]] = Field(default_factory=list, max_length=MAX_OBJECTS_PER_QUESTION)
    tables: list[Annotated[str, Field(max_length=_MAX_TABLE_LENGTH)]] = Field(default_factory=list, max_length=MAX_OBJECTS_PER_QUESTION)

    @model_validator(mode="after")
    def _asks_within_the_ceiling(self) -> Self:
        if not (0 < len(self.objects) + len(self.tables) <= MAX_OBJECTS_PER_QUESTION):
            raise ValueError(f"a check names between 1 and {MAX_OBJECTS_PER_QUESTION} objects and tables")
        return self


class TableDecision(BaseModel):
    """The answer about one table asked about by name.

    `table_uuid` and `namespace_uuid` identify the table the name names now, and are given only when access is allowed.
    """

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
    """One verdict per object asked about, and one decision per table, keyed by the name it was asked by."""

    model_config = ConfigDict(frozen=True)

    allowed: dict[str, bool] = Field(default_factory=dict)
    tables: dict[str, TableDecision] = Field(default_factory=dict)


class DecisionListUsers(BaseModel):
    """Which users hold `relation` on `object`, directly or through another grant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relation: str = Field(min_length=1, max_length=_MAX_RELATION_LENGTH)
    object: str = Field(min_length=1, max_length=_MAX_OBJECT_LENGTH)


class DecisionListUsersResult(BaseModel):
    """The users' subject ids, sorted, and whether some may be missing."""

    model_config = ConfigDict(frozen=True)

    users: list[str]
    truncated: bool = Field(description="True when `users` may be missing people. Do not treat a person it leaves out as not holding the relation.")


__all__ = [
    "DECISIONS_PREFIX",
    "MAX_OBJECTS_PER_QUESTION",
    "DecisionCheck",
    "DecisionCheckResult",
    "DecisionListUsers",
    "DecisionListUsersResult",
    "TableDecision",
]
