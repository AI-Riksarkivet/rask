"""A lineage emitter that keeps what a door announces and builds no event. Set it as `app.state.lineage_emitter`, or pass
it to `emit_write_event`."""

from typing import Any

from catalog.core.lineage_emit import NO_FIELDS, EmitFields
from lakehouse.events.cloud_events import CloudEvent


class LineageEmitterDouble:
    """Keeps each announcement in `writes`, in order, as its keywords with its fields merged in."""

    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    async def project_for(self, warehouse_id: str) -> str | None:
        """No warehouse has a project here."""
        del warehouse_id
        return None

    async def emit_create(self, *, table_id: str, namespace: str, author: str | None, version: int, fields: EmitFields = NO_FIELDS) -> None:
        """Keep a create's announcement."""
        self.writes.append({"table_id": table_id, "namespace": namespace, "author": author, "version": version, **dict(fields)})

    async def emit_write(
        self, *, table_id: str, namespace: str, author: str | None, version: int | None, operation: str, fields: EmitFields = NO_FIELDS
    ) -> None:
        """Keep a write's announcement."""
        self.writes.append({"table_id": table_id, "namespace": namespace, "author": author, "version": version, "operation": operation, **dict(fields)})

    async def seal_write(
        self, *, table_id: str, namespace: str, author: str | None, version: int | None, operation: str, fields: EmitFields = NO_FIELDS
    ) -> CloudEvent | None:
        """Keep the announcement as `emit_write` does; no event is returned."""
        await self.emit_write(table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=fields)
        return None
