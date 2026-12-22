"""What each step of the audit reports of an object it did not act on: a refusal it judged, or a failure."""

from pydantic import BaseModel


class Refused(BaseModel):
    """One object a step judged and left as it is, and why."""

    kind: str
    id: str
    #: Two drops of one name share an `id`, and only the uuid tells them apart.
    uuid: str | None = None
    reason: str


class Failed(BaseModel):
    """One object a step could not judge or could not act on. The next run asks again."""

    kind: str
    id: str
    uuid: str | None = None
    error: str


def named(fga_object: str) -> tuple[str, str]:
    """The kind and the id an OpenFGA object (`kind:id`) names."""
    kind, _, obj_id = fga_object.partition(":")
    return kind, obj_id
