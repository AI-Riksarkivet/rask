"""A uuid reader that resolves nothing, for a test that calls a door's function directly rather than through a request.

A door names its objects by the uuids the catalog minted (ADR 0173 §10). Through a request the catalog reads them with
``catalog.api.dependencies.ObjectUuids``; a test driving a door whose claim is not about the uuids passes this, so its
events name no uuid but one the door resolved itself.
"""

from typing import cast

from catalog.api.dependencies import ObjectUuids
from lakehouse.events.control_events import ControlUuids
from lakehouse.events.lineage_events import DatasetUuids


class _NoObjectUuids:
    """``ObjectUuids``' whole signature, answering only the uuid a door passes in."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        return DatasetUuids(table_uuid=uuid)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        return None

    async def namespace(self, segments: list[str]) -> ControlUuids:
        return ControlUuids()

    async def namespace_of(self, name: str) -> str | None:
        return None


NO_OBJECT_UUIDS = cast(ObjectUuids, _NoObjectUuids())
