"""Holds a table's pass when the object store reports a write under the table.

That pass reads the table's recorded files again, so a file overwritten in place is found within the commit delay. The
table's regular recheck still finds it when an event is lost. Deletes are ignored: maintenance's own cleanup deletes, and
acting on them would hold a pass after every pass.
"""

import logging
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Final
from urllib.parse import unquote_plus

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lakehouse.database import Database
from lakehouse.lancekit import table_layout
from lakehouse.process.turns import loop_turn
from lakehouse.records import table_rows
from maintenance.core.config import MaintenanceSettings
from maintenance.services.naming import claimed_location
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task


log = logging.getLogger(__name__)

#: The directories of a table that a vended writer may put files under, so the only places a file can be overwritten.
_WRITABLE_DIRECTORIES: Final = frozenset(glob.split("/", 1)[0] for glob in (*table_layout.WRITER_PUT_GLOBS, table_layout.BRANCH_STAGING_GLOB))
_WRITE: Final = "s3:ObjectCreated:"
#: How long a replica remembers which table is at a root, and that none is, so the many objects of one commit cost one
#: read of the database.
_CLAIM_SECONDS: Final = 300.0
_NO_CLAIM_SECONDS: Final = 30.0
#: How many entries each memory keeps.
_REMEMBERED: Final = 4096


class StoredKey(BaseModel):
    """One object a store event names, and whether the event wrote it."""

    model_config = ConfigDict(frozen=True)

    bucket: str
    key: str
    written: bool


class _Bucket(BaseModel):
    name: str = Field(min_length=1)


class _Object(BaseModel):
    key: str = Field(min_length=1)


class _Entity(BaseModel):
    bucket: _Bucket
    stored: _Object = Field(validation_alias="object")


class _Record(BaseModel):
    """One record of a store event."""

    event_name: str = Field(default="", validation_alias="eventName")
    s3: _Entity

    @model_validator(mode="before")
    @classmethod
    def _unwrapped(cls, record: object) -> object:
        """RustFS puts each record under `data`; S3 sends it bare."""
        if isinstance(record, dict) and isinstance(record.get("data"), dict):
            return record["data"]
        return record


class _StoreEvent(BaseModel):
    records: list[_Record] = Field(validation_alias="Records")


def stored_keys(body: bytes) -> list[StoredKey]:
    """Every object the store event `body` names, its key URL-decoded.

    Raises:
        ValueError: `body` is not JSON, or a record names no bucket or key.
    """
    event = _StoreEvent.model_validate_json(body)
    return [
        StoredKey(bucket=record.s3.bucket.name, key=unquote_plus(record.s3.stored.key), written=record.event_name.startswith(_WRITE))
        for record in event.records
    ]


def table_roots(stored: StoredKey) -> list[str]:
    """Every place (`<bucket>/<prefix>`) a table holding this object could be rooted at, shallowest first.

    Several are possible, since a prefix above the table may be named like one of its directories.
    """
    segments = stored.key.split("/")
    return ["/".join([stored.bucket, *segments[:at]]) for at in range(1, len(segments)) if segments[at] in _WRITABLE_DIRECTORIES]


class StoreEvents:
    """Holds the pass of each table that one replica's store events write under."""

    def __init__(self, settings: MaintenanceSettings, queue: TaskQueue, *, database: Database) -> None:
        self._settings = settings
        self._queue = queue
        self._database = database
        #: A root to when its answer expires and the task of the table there, or `None` for no table.
        self._found: dict[str, tuple[float, Task | None]] = {}
        #: A table's uuid to when the follow-up this replica held for it fires.
        self._holding: dict[str, float] = {}

    async def hold_passes(self, body: bytes) -> int:
        """Hold the pass of each table the event `body` writes under, and return how many were not held already.

        Raises:
            ValueError: `body` is no store event.
            ServiceUnavailableError: The catalog's database did not answer.
            QueueUnavailableError: The bus did not take a follow-up.
        """
        tables: dict[str, Task] = {}
        for stored in stored_keys(body):
            if stored.written and (task := await self._table_of(stored)) is not None:
                tables[task.uuid] = task
        now, held = monotonic(), 0
        delay = self._settings.commit_pass_delay_seconds
        for task in tables.values():
            if self._holding.get(task.uuid, 0.0) > now:
                continue
            if await self._queue.follow_up(task, datetime.now(UTC) + timedelta(seconds=delay)):
                self._remember(self._holding, task.uuid, now + delay)
                held += 1
        return held

    async def _table_of(self, stored: StoredKey) -> Task | None:
        for root in table_roots(stored):
            now = monotonic()
            until, task = self._found.get(root, (0.0, None))
            if until <= now:
                task = await self._claimed(root)
                self._remember(self._found, root, (now + (_CLAIM_SECONDS if task is not None else _NO_CLAIM_SECONDS), task))
            if task is not None:
                return task
        return None

    @loop_turn()  # here and not around the event, since most events are answered from memory and read nothing
    async def _claimed(self, root: str) -> Task | None:
        """The pass of the table whose row holds the store key `root`, or `None`.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        async with self._database.reading() as session:
            held = (await table_rows.at_keys(session, [root])).get(root)
        if held is None:
            return None
        return Task(kind="table", uuid=held.uuid, location=claimed_location(self._settings.resolved_control_root, held))

    @staticmethod
    def _remember[V](memory: dict[str, V], key: str, value: V) -> None:
        memory.pop(key, None)
        memory[key] = value
        while len(memory) > _REMEMBERED:
            memory.pop(next(iter(memory)))
