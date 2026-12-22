"""What a door files before a change it will announce: the announcement, and the evidence that the change landed.

If the door stops before it announces, the relay of events owed reads the evidence once the lease has passed, and sends the
announcement only if the change landed. The evidence shows that a change landed, not which request made it. So a retry
reuses the event id an earlier request filed for the same change, and a reader can drop the repeat by its id.
"""

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from catalog.services import request_lease
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids


#: How long a filing belongs to its door. No request runs this long, so past it the door has stopped.
LEASE = request_lease.LEASE


class _Evidence(BaseModel):
    """What the store shows once a change has landed.

    Unknown fields are refused because one may reverse what the evidence means. The relay sends nothing for a filing it
    cannot read, removes it once its lease has passed, and counts it in `catalog.events_owed.filings_unreadable`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


class TupleGone(_Evidence):
    """A revoke landed: OpenFGA holds no such tuple."""

    kind: Literal["tuple_gone"] = "tuple_gone"
    user: str
    relation: str
    object: str


class TupleHeld(_Evidence):
    """A grant landed: OpenFGA holds the tuple as it was asked, for good or under a condition.

    The condition is read from the filed event (`extra.condition` and `extra.condition_context`). Do not add it as a field
    here: during an upgrade the older pods would refuse the field and delete the filing.
    """

    kind: Literal["tuple_held"] = "tuple_held"
    user: str
    relation: str
    object: str


class NameResolves(_Evidence):
    """A declare, register, rename, undrop or create landed: the name `segments` leads to the table `uuid`.

    For a create the table must also be `written`, its first version made by this `attempt`: several requests may try to
    write a declared table, and only the one that wrote it first created it.
    """

    kind: Literal["name_resolves"] = "name_resolves"
    segments: list[str]
    uuid: str
    #: Whether the table must hold a version. A table that is only declared holds none.
    written: bool = False
    #: The create's attempt, which the first version carries as `rask.create_attempt`.
    attempt: str | None = None


class Unregistered(_Evidence):
    """A destroying drop or a deregister landed: the table `uuid` has no name any more and is not in the trash.

    Both `segments` and the name the row of `location` holds now are looked up, since a rename since the filing moves the
    name and leaves the table registered. If the door died and somebody else then removed the table, the evidence holds
    too, and this door's event is sent beside theirs: a `table_deregistered` for a table that was in fact dropped.
    """

    kind: Literal["unregistered"] = "unregistered"
    segments: list[str]
    #: `None` for a table with no uuid. It is unregistered once its name does not lead to `location` and no row, not even
    #: one of an unfinished door, holds the location.
    uuid: str | None
    location: str


class NamespaceResolves(_Evidence):
    """The name `segments` leads to the namespace `uuid`, or with `held` false does not: a drop landed."""

    kind: Literal["namespace_resolves"] = "namespace_resolves"
    segments: list[str]
    uuid: str
    held: bool


class RefAt(_Evidence):
    """A create, update or delete of a tag or a branch landed, as the refs of the dataset at `location` show.

    With neither `gone` nor `version` it is a create: the ref exists and was created at or after `since`. With a `version` it
    is an update: the tag points at that version of `branch`, and was moved at or after `since`. If the door died and
    somebody else then deleted the same ref, `gone` holds too, and both deletes are announced.
    """

    kind: Literal["ref_at"] = "ref_at"
    location: str
    ref: Literal["tag", "branch"]
    name: str
    #: The change is a delete.
    gone: bool = False
    since: datetime | None = None
    branch: str | None = None
    version: int | None = None
    #: For a delete, which ref of that name it was: a tag's `createdAt` or a branch's `branch_identifier`. One created
    #: again under the name since does not hide the delete.
    identifier: str | None = None


class NamespaceCreated(_Evidence):
    """A namespace's create landed: its name leads to the namespace `uuid`, and its parent is still `parent`.

    Whoever judges this also finishes the create: it writes the `parent` tuple, which a door that stopped early never wrote,
    before the event goes out. A parent that was dropped and created again does not match, so the tuple can never give
    sight of a parent the create was not authorized on.
    """

    kind: Literal["namespace_created"] = "namespace_created"
    segments: list[str]
    uuid: str
    #: The OpenFGA object the door was authorized on. `None` when authorization is off and the backend names no parent.
    parent: str | None
    #: Who the `parent` tuple is written for.
    actor: str


class ProjectStands(_Evidence):
    """A project's create landed: the database holds its row."""

    kind: Literal["project_stands"] = "project_stands"
    project: str


class ProjectGone(_Evidence):
    """A project's delete landed: the database holds no row of it."""

    kind: Literal["project_gone"] = "project_gone"
    project: str


class WarehouseEnded(_Evidence):
    """A warehouse's delete landed: its row is gone, or marks it deleted."""

    kind: Literal["warehouse_ended"] = "warehouse_ended"
    warehouse: str


class PrincipalRecorded(_Evidence):
    """A principal's offboarding landed: the database holds the record of its deletion."""

    kind: Literal["principal_recorded"] = "principal_recorded"
    principal: str


class RoleEnded(_Evidence):
    """A role's end landed: `project` has no such role."""

    kind: Literal["role_ended"] = "role_ended"
    project: str
    role: str


class TrashedUnder(_Evidence):
    """A recoverable drop landed: the row of the table `uuid` is marked dropped by this `attempt`.

    The table's name is no evidence of it, since a rename takes the name away from a table that was never dropped.
    """

    kind: Literal["trashed_under"] = "trashed_under"
    uuid: str
    attempt: str


type Evidence = Annotated[
    TupleGone
    | TupleHeld
    | NameResolves
    | Unregistered
    | NamespaceResolves
    | NamespaceCreated
    | RefAt
    | ProjectStands
    | ProjectGone
    | WarehouseEnded
    | PrincipalRecorded
    | RoleEnded
    | TrashedUnder,
    Field(discriminator="kind"),
]


class ControlMessage(BaseModel):
    """A control event. Every send of it carries the same `event_id`."""

    model_config = ConfigDict(frozen=True)

    lane: Literal["control"] = "control"
    event: CatalogControlEvent


class LineageMarker(BaseModel):
    """A lineage event for a change to a table as a whole, such as a rename or a drop."""

    model_config = ConfigDict(frozen=True)

    lane: Literal["lineage"] = "lineage"
    segments: list[str]
    author: str | None
    operation: str
    uuids: DatasetUuids
    source_uri: str | None = None
    renamed_from: list[str] | None = None
    #: The person a service made the change for, as the request claimed in `x-lance-originator`.
    originator: str | None = None
    #: Fixed when the marker is filed. The run id derives from it, so the door and the relay send one run.
    event_time: str


type Message = Annotated[ControlMessage | LineageMarker, Field(discriminator="lane")]


class Announcement(BaseModel):
    """One message, to send only once its evidence holds."""

    model_config = ConfigDict(frozen=True)

    evidence: Evidence
    message: Message


def unidentified_table_deregistered(segments: list[str], *, location: str, actor: str | None) -> Announcement:
    """The `table_deregistered` announcement of a table that has no uuid. The event names it `table:<name>` instead."""
    canonical = fga_ids.canonical_object_id(segments)
    event = CatalogControlEvent(
        action="table_deregistered",
        object_type="table",
        object_id=fga_ids.addressed_object("table", canonical),
        object_name=canonical,
        actor=actor,
        extra={},
    )
    return Announcement(evidence=Unregistered(segments=segments, uuid=None, location=location), message=ControlMessage(event=event))


def identity(announcement: Announcement) -> str:
    """A key that is equal for two announcements that are one event: the same evidence, lane and action.

    On the lineage lane the author must be the same too, because a run belongs to the first author recorded for it.
    """
    message = announcement.message
    told = (message.event.action,) if isinstance(message, ControlMessage) else (message.operation, message.author)
    return json.dumps([announcement.evidence.model_dump(mode="json"), message.lane, *told], sort_keys=True)


def reusing(current: Announcement, *, event_id: str, event_time: str | None) -> Announcement:
    """`current` under the id of the event an earlier request filed for the same change.

    A control event takes the earlier `event_id`. A marker takes the earlier `event_time`, which its id derives from.
    """
    message = current.message
    if isinstance(message, ControlMessage):
        return current.model_copy(update={"message": ControlMessage(event=message.event.model_copy(update={"event_id": event_id}))})
    if event_time is None:
        return current
    return current.model_copy(update={"message": message.model_copy(update={"event_time": event_time})})


class Filed(BaseModel):
    """What an `intended` row of `rask.events_owed` holds as its evidence. Unknown fields are refused, as in `_Evidence`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    door: str
    #: The object the change is made on.
    target: str
    identity: str
    evidence: Evidence
    #: The lane is switched off. The filing is still judged, because judging one may finish its change, and then deleted
    #: instead of sent.
    silent: bool = False
