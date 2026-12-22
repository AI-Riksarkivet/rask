"""A uuid reader that finds nothing, for a test that calls a door's function without a request.

The events such a test sees name only the uuids the door found by itself.
"""

from typing import cast

from catalog.api.dependencies import ObjectUuids
from lakehouse.events.control_events import ControlUuids
from lakehouse.events.lineage_events import DatasetUuids


class _NoObjectUuids:
    """Stands in for `ObjectUuids` and answers only a uuid that the door passes in."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        return DatasetUuids(table_uuid=uuid)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        return None

    async def namespace(self, segments: list[str]) -> ControlUuids:
        return ControlUuids()

    async def namespace_of(self, name: str) -> str | None:
        return None


NO_OBJECT_UUIDS = cast(ObjectUuids, _NoObjectUuids())
