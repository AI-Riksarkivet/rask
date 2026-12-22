"""A table or namespace, by its name and the uuid its grants and records are kept under."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_ids


class GovernedObject(BaseModel):
    """A table or namespace that has a uuid."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["table", "namespace"]
    segments: list[str]
    uuid: str
    #: A table's location. Empty for a namespace, which has none.
    location: str = ""

    def fga_object(self) -> str:
        """The OpenFGA object its grants are on, `table:<uuid>` or `namespace:<uuid>`."""
        return fga_ids.object_of(self.kind, self.uuid)


class UnidentifiedTable(BaseModel):
    """A table whose location no row holds, so it has no uuid, and no grant or record kept under one."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    location: str


class Descendants(BaseModel):
    """What a cascade listed under the namespace it removes."""

    model_config = ConfigDict(frozen=True)

    identified: list[GovernedObject]
    unidentified: list[UnidentifiedTable]
