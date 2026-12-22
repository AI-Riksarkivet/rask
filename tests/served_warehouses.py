"""A tenant warehouse as its create door leaves it, without calling the door. The test needs an object store, `moto_url`."""

from collections.abc import Mapping
from secrets import token_hex
from typing import Any

from lance_namespace import LanceNamespace, connect

from catalog.core.config import Settings
from catalog.services import warehouses
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding


def serve_warehouse(database_url: str, settings: Settings, record: Mapping[str, Any]) -> WarehouseRecord:
    """Make `record`'s bucket, its row in the catalog's database and its row in the directory catalog at the bucket's root.

    A bucket `record` does not name gets a unique name: moto's buckets are process-global, so a reused name would show
    this test another test's objects.
    """
    served = seeding.warehouse({"bucket": f"{record['id']}-{token_hex(4)}", **record})
    warehouses.provision_bucket(served.bucket, settings.storage_options(), warehouse_id=served.id, claim=warehouses.BucketClaim.HELD)
    seeding.put_warehouse(database_url, served.model_dump(mode="json"))
    warehouses.ensure_catalog_row(catalog_of(settings, served), served.id)
    return served


def catalog_of(settings: Settings, warehouse: WarehouseRecord) -> LanceNamespace:
    """The directory catalog at the root of `warehouse`'s bucket."""
    return connect("dir", settings.namespace_properties(root=warehouse.root_uri))
