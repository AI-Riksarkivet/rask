"""A warehouse delete ends the trash that is its own and no other warehouse's ([[LH-495]], LH-102).

A recoverable drop keeps a row, the object's grants, its policy and its location's claim for an undrop. Deleting the
warehouse ends them, so it must pick out exactly its own: the rows whose name begins with the warehouse's id
([[LH-593]]). One project may back two warehouses with one bucket, so a row in the same bucket under the other
warehouse's name, and one under a warehouse whose id merely begins with the same letters, is never ended by this delete.

Driven over the rows the doors write in the catalog's database.
"""

import asyncio
from uuid import uuid4

from catalog.services import warehouses
from lakehouse.records.trash import TrashKind, TrashRecord
from tests import seeding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.postgres_server import PostgresDatabase


def _trash(database: PostgresDatabase, canonical_id: str, location: str = "", *, kind: TrashKind = "table") -> None:
    seeding.put_trash(database.url, str(uuid4()), name=canonical_id, kind=kind, location=location)


def _owned_by(warehouse: str) -> list[TrashRecord]:
    async def _read() -> list[TrashRecord]:
        async with opened_catalog_database() as database, database.reading() as session:
            return await warehouses.trash_owned_by(session, warehouse)

    return asyncio.run(_read())


def test_the_trash_a_warehouse_ends_is_its_own_and_each_child_comes_before_its_parent(catalog_database: PostgresDatabase) -> None:
    _trash(catalog_database, "acme-work$bronze$trashed", "s3://acme-bkt/a_bronze$trashed")
    _trash(catalog_database, "acme-work$silver", kind="namespace")
    _trash(catalog_database, "acme-work$silver$inner", kind="namespace")
    _trash(catalog_database, "acme-work$silver$inner$s", "s3://acme-bkt/b_silver$inner$s")
    _trash(catalog_database, "acme-work$silver$declared")
    _trash(catalog_database, "acme-gold$gold$g", "s3://acme-bkt/d_gold$g")
    _trash(catalog_database, "acme-gold$platinum", kind="namespace")
    _trash(catalog_database, "acme-workshop$p$t", "s3://acme-bkt/e_p$t")
    _trash(catalog_database, "lance_catalog$beta$t", "s3://estate-bkt/f_beta$t")

    owned = _owned_by("acme-work")

    ended = [(record.kind, record.id) for record in owned]
    assert sorted(ended) == [
        ("namespace", "acme-work$silver"),
        ("namespace", "acme-work$silver$inner"),
        ("table", "acme-work$bronze$trashed"),
        ("table", "acme-work$silver$declared"),
        ("table", "acme-work$silver$inner$s"),
    ]
    assert [name for kind, name in ended if kind == "namespace"] == ["acme-work$silver$inner", "acme-work$silver"]
    assert [kind for kind, _ in ended] == sorted((kind for kind, _ in ended), key=lambda kind: kind == "namespace"), "a namespace came before a table"
