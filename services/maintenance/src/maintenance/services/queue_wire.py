"""The names and subjects of maintenance's work queue on the bus, and a task as its message carries it.

The chart's stream Job (`chart/templates/nats-stream-job.yaml`) declares the streams, consumers and bucket under these
names, so a change here is a change there.

* `MAINTENANCE_TASKS` holds one message per subject and refuses a second, so a table is never passed twice at once.
* `MAINTENANCE_SCHEDULES` holds when each task is next due and fires it into `maintenance.due.*`, which the worker moves
  onto the queue. A stream that holds schedules cannot also refuse new messages (NATS ADR-51), hence two streams.
"""

from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lakehouse.naming import is_canonical_uuid


TASKS_STREAM: Final = "MAINTENANCE_TASKS"
SCHEDULES_STREAM: Final = "MAINTENANCE_SCHEDULES"
#: The object store's change events.
STORE_EVENTS_STREAM: Final = "STORE_EVENTS"
#: The catalog's announcements of every governed write.
ARRIVALS_STREAM: Final = "LINEAGE"
TASK_CONSUMER: Final = "maintenance-worker"
DUE_CONSUMER: Final = "maintenance-due"
STORE_EVENTS_CONSUMER: Final = "maintenance-store-events"
ARRIVALS_CONSUMER: Final = "maintenance-arrival"

BUS_USER: Final = "maintenance-worker"
#: Private to this bus user, so no other user can read the tasks it fetches or the answers it gets.
INBOX_PREFIX: Final = f"_INBOX_{BUS_USER}"
#: The key-value bucket of the claims passes take on their tables. Its max age is the task consumer's ack wait.
CLAIMS_BUCKET: Final = "MAINTENANCE_CLAIMS"
#: The shortest interval between two orphan checks of a table, in hours.
ORPHAN_CHECK_FLOOR_HOURS: Final = 24
_FOLLOW_UP: Final = "followup"

type TaskKind = Literal["table", "trash", "audit", "scan", "orphans"]
#: The kinds that have a schedule per table or trash record.
type HeldKind = Literal["table", "trash", "orphans"]
type Area = Literal["task", "schedule", "due"]


class Task(BaseModel):
    """One unit of maintenance work, as its message carries it."""

    model_config = ConfigDict(frozen=True)

    kind: TaskKind
    #: The table's or the trashed object's; empty for the audit and the scan.
    uuid: str = ""
    #: The table's location as its row records it.
    location: str = ""
    #: The trashed object's kind, for a `trash` task.
    trashed: Literal["table", "namespace"] = "table"
    #: The interval an `orphans` check was held at, in hours, from which its next one is computed.
    interval_hours: int = Field(default=ORPHAN_CHECK_FLOOR_HOURS, ge=1)

    @model_validator(mode="after")
    def _names_what_its_subject_is_built_from(self) -> Self:
        """The uuid is a token of the subject and of the claim's key, where a dot or wildcard would name another task's."""
        if self.kind in ("audit", "scan"):
            if self.uuid:
                raise ValueError(f"a {self.kind} task names no object, and this one names {self.uuid!r}")
        elif not is_canonical_uuid(self.uuid):
            raise ValueError(f"a {self.kind} task names its object by uuid, and {self.uuid!r} is none")
        return self

    def ended(self) -> Task:
        """This task as its next try is held after a worker ended it: an orphan check starts again at the floor."""
        return self.model_copy(update={"interval_hours": ORPHAN_CHECK_FLOOR_HOURS}) if self.kind == "orphans" else self

    def subject(self, area: Area) -> str:
        """The subject of this task's message: on the queue, held as a schedule, or fired from one."""
        return f"maintenance.{area}.{self.kind}" if self.kind in ("audit", "scan") else f"maintenance.{area}.{self.kind}.{self.uuid}"

    def follow_up_subject(self, area: Literal["schedule", "due"]) -> str:
        """The subject a commit's follow-up is held on or fired into, apart from the schedule a pass writes."""
        return f"maintenance.{area}.{_FOLLOW_UP}.{self.kind}.{self.uuid}"
