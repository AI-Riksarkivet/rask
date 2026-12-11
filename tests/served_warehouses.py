"""A tenant warehouse as its create door leaves one, for a test that arranges one without the door: its bucket on the
estate's store, its row in the catalog's database, and its own row in the directory catalog at its bucket's root.

A warehouse is served from its bucket's root and nowhere else, so a test that reads or writes beneath one runs against
an object store, the root conftest's ``moto_url``. Its bucket is named uniquely unless the record names one: a moto
server's backends are process-global, so a bucket a test before this one filled on the same worker would answer this
test's reads.
"""

from collections.abc import Mapping
from secrets import token_hex
from typing import Any

from lance_namespace import LanceNamespace, connect

from catalog.core.config import Settings
from catalog.services import warehouses
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding


def serve_warehouse(database_url: str, settings: Settings, record: Mapping[str, Any]) -> WarehouseRecord:
    """Provision ``record``'s warehouse as its create door does, on the store and the database ``settings`` and
    ``database_url`` name; the warehouse as its row reads."""
    served = seeding.warehouse({"bucket": f"{record['id']}-{token_hex(4)}", **record})
    warehouses.provision_bucket(served.bucket, settings.storage_options(), warehouse_id=served.id, claim=warehouses.BucketClaim.HELD)
    seeding.put_warehouse(database_url, served.model_dump(mode="json"))
    warehouses.ensure_catalog_row(catalog_of(settings, served), served.id)
    return served


def catalog_of(settings: Settings, warehouse: WarehouseRecord) -> LanceNamespace:
    """The directory catalog at the root of ``warehouse``'s bucket, opened as the catalog opens a warehouse's."""
    return connect("dir", settings.namespace_properties(root=warehouse.root_uri))
