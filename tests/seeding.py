"""Control-root records and rows of the catalog's database a test puts in place before the door it drives runs, and one
it reads back.

Each write is whole and unconditional, which no door's is: a door creates a record on its absence and changes it on
its ETag, and a row in a transaction that locks it, so these stand for the state an earlier request left, never for a
request.
"""

from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from lakehouse.database import SCHEMA
from lakehouse.records import control_prefixes, maintenance_due, maintenance_policies, trash
from lakehouse.records.maintenance_due import DueRecord
from lakehouse.records.record_store import put_record
from lakehouse.records.warehouse_records import WarehouseRecord
from lakehouse.storage.options import StorageOptions


def put_warehouse(control_root: str, storage_options: StorageOptions, record: dict[str, str]) -> None:
    """Hold ``record`` as the warehouse ``record["id"]``'s registry record, at the root of its bucket where it names no
    root, as the door that registers a warehouse writes one."""
    rooted = {"root_uri": f"s3://{record['bucket']}", **record} if "bucket" in record else record
    put_record(control_root, storage_options, f"{control_prefixes.WAREHOUSES}/{record['id']}.json", record=rooted)


def warehouse(record: dict[str, str]) -> WarehouseRecord:
    """``record`` as the warehouse record the registry would read it as, with what a test did not name filled in: a
    bucket named as the warehouse, the root of that bucket, and the project ``acme``."""
    bucket = record.get("bucket", record["id"])
    return WarehouseRecord.model_validate({"bucket": bucket, "root_uri": f"s3://{bucket}", "project": "acme", **record})


def put_project(control_root: str, storage_options: StorageOptions, record: dict[str, str]) -> None:
    """Hold ``record`` as the project ``record["id"]``'s registry record."""
    put_record(control_root, storage_options, f"{control_prefixes.PROJECTS}/{record['id']}.json", record=record)


def policy(record: dict[str, Any] | maintenance_policies.PolicyRecord) -> maintenance_policies.PolicyRecord:
    """``record`` as the policy every reader reads."""
    return record if isinstance(record, maintenance_policies.PolicyRecord) else maintenance_policies.PolicyRecord.model_validate(record)


def put_policy(database_url: str, record: dict[str, Any] | maintenance_policies.PolicyRecord, *, set_by: str | None = None) -> None:
    """Hold ``record`` as the maintenance policy of the object it names, the row the catalog's database at
    ``database_url`` keeps for it, replacing any."""
    held = policy(record)
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.maintenance_policies (kind, key, name, location, buckets, settings, set_by)"  # noqa: S608 — the schema is a constant
            " VALUES (%(kind)s, %(key)s, %(name)s, %(location)s, %(buckets)s, %(settings)s, %(set_by)s)"
            " ON CONFLICT (kind, key) DO UPDATE SET name = excluded.name, location = excluded.location, buckets = excluded.buckets,"
            " settings = excluded.settings, set_by = excluded.set_by, set_at = now()",
            {
                "kind": held.kind,
                "key": held.key,
                "name": held.id,
                "location": held.location,
                "buckets": list(held.buckets),
                "settings": Jsonb(held.model_extra or {}),
                "set_by": set_by,
            },
        )


def read_policy(database_url: str, kind: str, key: str) -> maintenance_policies.PolicyRecord | None:
    """The maintenance policy the catalog's database at ``database_url`` keeps for the ``kind`` object ``key``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"SELECT kind, key, name, location, buckets, settings, set_by, set_at FROM {SCHEMA}.maintenance_policies"  # noqa: S608 — the schema is a constant
            " WHERE kind = %s AND key = %s",
            (kind, key),
        ).fetchone()
    return None if row is None else maintenance_policies.policy_record(maintenance_policies.PolicyRow(**row))


def put_cadence_stamp(
    control_root: str, storage_options: StorageOptions, record: dict[str, Any] | maintenance_policies.PolicyRecord, *, table_uuid: str, uri: str, at: str
) -> None:
    """Hold ``at`` as the cadence stamp of the dataset ``uri`` under the policy ``record``, whatever ``at`` spells: a
    stamp maintenance's own writer would refuse to write."""
    stamp = maintenance_policies.CadenceStamp.under(policy(record), datetime.now(UTC)).model_dump(mode="json")
    put_record(control_root, storage_options, maintenance_policies.cadence_key(table_uuid, uri), record={**stamp, "last_maintained_at": at})


def put_trash(control_root: str, storage_options: StorageOptions, record: dict[str, Any]) -> None:
    """Hold ``record`` as a trash record under the uuid it names, whatever it holds: one no drop would file, such as a
    record naming no uuid, is filed under the empty one."""
    key = trash.key(str(record.get("uuid") or ""), kind="namespace" if record.get("kind") == "namespace" else "table")
    put_record(control_root, storage_options, key, record=record)


def read_due(control_root: str, storage_options: StorageOptions, table_uuid: str) -> DueRecord | None:
    """The due record maintenance holds for the table ``table_uuid``, or ``None``."""
    name = maintenance_due.due_key(table_uuid).rsplit("/", 1)[-1]
    return maintenance_due.read_due_named(control_root, storage_options, name)
