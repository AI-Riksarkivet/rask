"""A create names its table alike in the lineage event and in the Lance file's metadata.

Were the two to differ, a lineage node would name one table and the file another.
"""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import pyarrow as pa
import pytest
from lance_namespace import CreateTableResponse

from catalog.api.announcing import Filing
from catalog.api.authz.context import AuthzContext
from catalog.core.config import Settings
from catalog.core.provenance_stamp import declare_dataset_id
from catalog.core.schema_facet import facet_fields
from catalog.services.announcement_intents import Announcement, Evidence
from catalog.services.tables.creation import CreatedTable
from catalog.services.tables.versions import CommitReadback
from lakehouse.arrow_ipc import encode_arrow_stream
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.lineage_emitter_double import LineageEmitterDouble
from tests.unit.named_resolver import NamedResolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


_DATASETS = "lance-namespace://rask.example.org/api/catalog"


def _settings() -> Settings:
    # A catalog that emits lineage must name the bus it publishes on, which this test never dials.
    return catalog_settings(
        root="",
        lineage_emit_enabled=True,
        bus={"RASK_BUS_URL": "nats://bus.test:4222", "RASK_BUS_USER": "catalog", "RASK_BUS_TOKEN_FILE": "/var/run/unread"},
        lineage_dataset_namespace=_DATASETS,
    )


class _NothingFiled:
    """The announcer of a keyless create whose name holds a table already: it files nothing and judges nothing."""

    originator: str | None = None

    async def landed(self, evidence: Evidence) -> bool:
        raise AssertionError(f"a keyless create judged {evidence}")

    @asynccontextmanager
    async def announcing(self, *, door: str, target: str, announcements: Sequence[Announcement]) -> AsyncGenerator[Filing]:
        assert not announcements, f"{door} filed {announcements} on {target}"
        yield Filing(cast(Any, self), uuid4(), reused={}, filed={}, ended=frozenset())


def test_create_handler_keeps_both_name_axes_identical(monkeypatch: pytest.MonkeyPatch) -> None:
    from catalog.api import table_create
    from catalog.api.idempotency import KeyedDoor
    from catalog.api.v1.endpoints import data

    stamped: dict[str, Any] = {}
    written: dict[str, pa.Table] = {}

    real_build_meta = table_create.build_lineage_metadata

    def _build_meta(*, namespace: str) -> dict[str, str]:
        stamped["namespace"] = namespace
        return real_build_meta(namespace=namespace)

    def _facade_create(_ns: object, _so: object, _segments: list[str], table: pa.Table, **_kw: object) -> Any:
        # The write is faked, and the table handed to it kept, since the metadata must be on it.
        written["table"] = table
        table_uuid = "0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01"
        readback = CommitReadback(version=1, schema_fields=facet_fields(table.schema), uri=None)
        return CreatedTable(response=CreateTableResponse(version=1, location=f"s3://lakehouse/{table_uuid}"), readback=readback, uuid=table_uuid)

    monkeypatch.setattr(table_create, "build_lineage_metadata", _build_meta)
    monkeypatch.setattr(table_create.creation, "create_table", _facade_create)

    emitter = LineageEmitterDouble()

    async def _created() -> object:
        async with opened_catalog_database() as database:
            return await data.create_table(
                database=database,
                context=AuthzContext(
                    client=cast(Any, object()),
                    settings=_settings(),
                    token=person("alice"),
                ),
                id="alpha$bronze$images",
                keyed=KeyedDoor(scope="anonymous", key=None),
                announcer=cast(Any, _NothingFiled()),
                ns=cast(Any, object()),
                root="s3://root",
                emitter=cast(Any, emitter),
                so=cast(Any, {}),  # unused on the native (non-blob) path this test drives
                data=encode_arrow_stream(pa.table({"id": [1]})),
                mode=None,
                properties=None,
                run=None,
                uuids=NO_OBJECT_UUIDS,
                resolver=NamedResolver(),
            )

    asyncio.run(_created())

    canonical = "alpha$bronze$images"
    (create,) = emitter.writes
    assert create["table_id"] == canonical
    assert create["namespace"] == "alpha$bronze"
    assert create["author"] == "dex~alice"
    # The namespace every lineage event names the catalog's datasets under.
    assert stamped["namespace"] == _DATASETS
    # `lineage.dataset_id` is not on it yet: the write, faked here, stamps the uuid once it has claimed the location.
    metadata = written["table"].schema.metadata or {}
    assert metadata.get(b"lineage.namespace") == _DATASETS.encode()
    assert [field["name"] for field in create["schema_fields"]] == ["id"]


def test_the_uuid_stamp_keeps_a_writers_other_schema_metadata() -> None:
    """Replacing the metadata would drop the keys other producers write."""
    table = pa.table({"v": [1]}).replace_schema_metadata({"lineage.run_id": "r-1", "owner": "data_eng"})

    stamped = declare_dataset_id(table, "4e5f6a7b-8c9d-4e0f-9a1b-2c3d4e5f6a7b")

    assert stamped.schema.metadata == {b"lineage.run_id": b"r-1", b"owner": b"data_eng", b"lineage.dataset_id": b"4e5f6a7b-8c9d-4e0f-9a1b-2c3d4e5f6a7b"}
