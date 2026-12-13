"""The table or namespace a door or a walk acts on, named with the uuid its records are keyed by."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from lakehouse.governed import fga_ids


class GovernedObject(BaseModel):
    """A table or namespace a door acts on: its name and the uuid every record kept for it is keyed by (ADR 0173 §8)."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["table", "namespace"]
    segments: list[str]
    uuid: str
    #: A table's location as its name resolved; empty for a namespace, which has none.
    location: str = ""

    def fga_object(self) -> str:
        """The FGA object its grants are held by: ``table:<uuid>`` or ``namespace:<uuid>`` ([[LH-524]])."""
        return fga_ids.object_of(self.kind, self.uuid)


class UnidentifiedTable(BaseModel):
    """A table a cascade listed whose location no row holds, so no uuid names it (ADR 0173 §6): it holds no grant, trash,
    protection, policy or provenance, each being kept under a uuid, and a schema revision that removed the catalog's
    records leaves such tables (ADR 0230 §13)."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    location: str


class Descendants(BaseModel):
    """What a cascade listed under the namespace it removes, read while it still stands: each object with its uuid, and
    apart from them each table no uuid identifies, which the cascade detaches with nothing of its own to end."""

    model_config = ConfigDict(frozen=True)

    identified: list[GovernedObject]
    unidentified: list[UnidentifiedTable]
