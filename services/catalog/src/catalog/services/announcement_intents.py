"""Announcements filed before the change they announce ([[LH-576]], ADR 0205): what each says, and the evidence that
shows its change landed.

A door that changes state and tells people about it (a grant added or revoked, a role or a project ended, a table
declared, registered, renamed, dropped or deregistered) announces only after its change, so a change that did not
happen is never announced. So the door files its announcements first, as ``intended`` rows of the catalog's events owed
(`catalog.services.events_owed`, ADR 0230 §7), each carrying a :class:`Filed`: the evidence that shows its change
landed, the object the change is made on, and what makes it one event with another request's. It makes its change, and
marks each owed as it sends it.

A filing its door left (it failed, or its process died) is judged by the catalog's relay of events owed once
:data:`LEASE` has passed since the filing, its door having stopped: each announcement goes out only where the store shows
its change landed (its :data:`Evidence`), as the event the door built, so one the door sent already arrives again under
its own id (a control event's ``event_id``, a marker's run derived from the time the door fixed) and its reader
recognises it.

The store shows a change landed, never whose request landed it: a request that failed before its change landed leaves
a filing a retry's change satisfies, and one that failed after it leaves a filing a retry announces again. So a door
reads what is filed on its object before it files, and announces each change an earlier request filed under the id that
request filed it with (:func:`identity`, :func:`reusing`): the retry, the earlier request and the relay then send one
event, and its reader keeps the copy that reaches it first.
"""

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.records import location_claims


#: How long a filing belongs to the door that filed it. A request runs at most the request deadline, so past this the
#: door has stopped and what it filed is the store's to decide.
LEASE = location_claims.LEASE


class _Evidence(BaseModel):
    """What a filing says the store shows once its change landed. Read exactly or not at all: a field the code does not
    know (one an earlier shape carried, ``held`` on a name's evidence) may reverse what the evidence means, so a filing
    whose evidence the code cannot read exactly is never judged: the relay sends nothing of it, and removes it once it
    has stood past its lease, counted in ``catalog.events_owed.filings_unreadable``."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class TupleGone(_Evidence):
    """A revoke landed: OpenFGA holds no such tuple."""

    kind: Literal["tuple_gone"] = "tuple_gone"
    user: str
    relation: str
    object: str


class TupleHeld(_Evidence):
    """A grant landed: OpenFGA holds the tuple."""

    kind: Literal["tuple_held"] = "tuple_held"
    user: str
    relation: str
    object: str


class NameResolves(_Evidence):
    """A table's name resolves to the table ``uuid`` names: a declare, a register, a rename or an undrop landed when the
    name names it."""

    kind: Literal["name_resolves"] = "name_resolves"
    segments: list[str]
    uuid: str


class Unregistered(_Evidence):
    """The table ``uuid`` names is registered under no name: it resolves neither at ``segments``, the name its door
    retired it from, nor at the name the claim on its ``location`` holds it under now, and the trash keeps it exactly
    where its door retires a table into the trash (``trashed``). A destroying drop, a deregister and a cascade's removal of
    a table landed so.

    Evidence about the table, never about a name alone: a rename hands the location's claim to the table's new name, so
    a table renamed since a door that never reached it is registered still, and nothing is announced of it. A table the
    trash keeps by a record written since the filing was retired by a recoverable drop, so a door that retires a table
    out of governance is not judged to have done it; a record written before the filing is a stale one a live table
    carried (an undrop that ended before clearing it, a cascade that failed before its detach), and a residue record a
    destroying drop leaves on bytes it could not delete keeps no table.

    TWO LIMITS. The store cannot tell which actor retired a table: once this door died, another actor's deregister or
    destroying drop satisfies the evidence too, and this door's event is sent as well, under its own ids (a dead
    deregister followed by another's destroying drop yields a ``table_deregistered`` for a table that was dropped). And a
    recoverable cascade files each table's trash record before its detach, so one that fails between the two leaves a
    record on a live table; the single drop's stamp (``TrashedUnder``) closes that for the drop door, and the cascade has
    no stamp. The stamp compared is the record's last write, so a stale record rewritten since the filing reads as a
    drop since (no step rewrites one while a filing on its object stands). A filing whose evidence the code cannot read
    exactly is removed unread by the relay once past its lease, with an ERROR line and a counter as its trace.
    """

    kind: Literal["unregistered"] = "unregistered"
    segments: list[str]
    uuid: str
    location: str
    trashed: bool


class NamespaceResolves(_Evidence):
    """A namespace's name resolves to the namespace ``uuid`` names (``held``), or no longer does: a namespace's drop
    landed when its name names no namespace or another one."""

    kind: Literal["namespace_resolves"] = "namespace_resolves"
    segments: list[str]
    uuid: str
    held: bool


class ProjectStands(_Evidence):
    """A project's create landed: the catalog's database holds the project's row."""

    kind: Literal["project_stands"] = "project_stands"
    project: str


class ProjectGone(_Evidence):
    """A project's delete landed: the catalog's database holds no row of the project."""

    kind: Literal["project_gone"] = "project_gone"
    project: str


class WarehouseEnded(_Evidence):
    """A warehouse's delete landed: no warehouse of the id stands, its row removed or kept as a deleted warehouse's."""

    kind: Literal["warehouse_ended"] = "warehouse_ended"
    warehouse: str


class PrincipalRecorded(_Evidence):
    """A principal's offboarding landed: the catalog's database holds its deletion record."""

    kind: Literal["principal_recorded"] = "principal_recorded"
    principal: str


class RoleEnded(_Evidence):
    """A role's end landed: ``project`` no longer holds the role standing."""

    kind: Literal["role_ended"] = "role_ended"
    project: str
    role: str


class TrashedUnder(_Evidence):
    """A recoverable drop of the table ``uuid`` names landed: the trash record that drop filed under the id it minted
    (``attempt``, ``lakehouse.records.trash.TrashRecord.drop``) is stamped detached, or, left unstamped, the location's
    claim shows the drop detached the table (``catalog.api.announcing.Announcer.landed``). Evidence about the table and
    this drop, never about a name: a name stops naming a table its drop never reached once a rename moves it."""

    kind: Literal["trashed_under"] = "trashed_under"
    trash_kind: Literal["table"] = "table"
    uuid: str
    attempt: str


type Evidence = Annotated[
    TupleGone
    | TupleHeld
    | NameResolves
    | Unregistered
    | NamespaceResolves
    | ProjectStands
    | ProjectGone
    | WarehouseEnded
    | PrincipalRecorded
    | RoleEnded
    | TrashedUnder,
    Field(discriminator="kind"),
]


class ControlMessage(BaseModel):
    """A control event, built by its door before the change, so every send of it carries its ``event_id``."""

    model_config = ConfigDict(frozen=True)

    lane: Literal["control"] = "control"
    event: CatalogControlEvent


class LineageMarker(BaseModel):
    """A table's lifecycle marker on the lineage lane, as its door emits it (``catalog.core.lineage_emit.emit_write_event``)."""

    model_config = ConfigDict(frozen=True)

    lane: Literal["lineage"] = "lineage"
    segments: list[str]
    author: str | None
    operation: str
    uuids: DatasetUuids
    source_uri: str | None = None
    renamed_from: list[str] | None = None
    #: The person a service made the change for, as the door's request claimed it (``x-lance-originator``), so the relay
    #: names them as the door would have.
    originator: str | None = None
    #: When the door announced the change, fixed at its filing: the marker's run id is derived from it, so the door's
    #: emit and the relay's are one run (``catalog.core.commit_ids.lifecycle_run_id``).
    event_time: str


type Message = Annotated[ControlMessage | LineageMarker, Field(discriminator="lane")]


class Announcement(BaseModel):
    """One message, sent once the store shows its change landed."""

    model_config = ConfigDict(frozen=True)

    evidence: Evidence
    message: Message


def identity(announcement: Announcement) -> str:
    """What makes two filed announcements one event: the same change (its evidence), told on the same lane as the same
    action, and on the lineage lane by the same author, since lineage binds a run to the first author it records for it.
    A control event's reader keeps the first copy of an id, whoever it names as the actor."""
    message = announcement.message
    told = (message.event.action,) if isinstance(message, ControlMessage) else (message.operation, message.author)
    return json.dumps([announcement.evidence.model_dump(mode="json"), message.lane, *told], sort_keys=True)


def reusing(current: Announcement, *, event_id: str, event_time: str | None) -> Announcement:
    """``current`` as one event with what an earlier request filed for the same change (:func:`identity`): a control event
    as ``current`` tells it under the earlier ``event_id``, a marker at the earlier ``event_time``, which its run id, and
    so its event's id, derive from."""
    message = current.message
    if isinstance(message, ControlMessage):
        return current.model_copy(update={"message": ControlMessage(event=message.event.model_copy(update={"event_id": event_id}))})
    if event_time is None:
        return current
    return current.model_copy(update={"message": message.model_copy(update={"event_time": event_time})})


class Filed(BaseModel):
    """What an ``intended`` row carries as its evidence: the door that filed it, the object its change is made on, the
    evidence its judge reads, what makes it one event with another filing's (:func:`identity`), and the store's clock when
    it was filed, which a record the store stamped since is ordered against (``Unregistered``), where its evidence reads
    one. Read exactly or not at all, as :class:`_Evidence` is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    door: str
    target: str
    identity: str
    evidence: Evidence
    filed_at: datetime | None = None
