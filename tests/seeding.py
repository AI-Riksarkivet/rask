"""Control-root records and rows of the catalog's database a test puts in place before the door it drives runs, and one
it reads back.

Each write is whole and unconditional, which no door's is: a door creates a record on its absence and changes it on
its ETag, and a row in a transaction that locks it, so these stand for the state an earlier request left, never for a
request.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from lakehouse.database import SCHEMA
from lakehouse.records import maintenance_due, maintenance_policies, trash
from lakehouse.records.maintenance_due import DueRecord
from lakehouse.records.project_records import ProjectRecord, ProjectRow, project_record
from lakehouse.records.record_store import put_record
from lakehouse.records.warehouse_records import WarehouseRecord, WarehouseRow, warehouse_record
from lakehouse.storage.options import StorageOptions


#: Every column of a project's row, with what a seed that names none of it holds.
_PROJECT_DEFAULTS: Final[Mapping[str, Any]] = {"created_by": None, "protected": False, "protected_by": None, "managed_by": None, "deleting_by": None}
#: Every column of a warehouse's row but its id, project and bucket, with what a seed that names none of it holds.
_WAREHOUSE_DEFAULTS: Final[Mapping[str, Any]] = {
    "endpoint": None,
    "delete_mode": None,
    "trash_grace_days": None,
    "status": "active",
    "protected": False,
    "protected_by": None,
    "managed_by": None,
    "primary": False,
    "deleted_at": None,
    "deleting_by": None,
}


def _warehouse_fields(record: Mapping[str, Any], *, project: str | None = None) -> dict[str, Any]:
    """``record`` as every field of a warehouse's row: a bucket named as the warehouse where it names none, its delete
    profile as the mode and grace it holds, ``project`` where it names none, and now as its creation.

    Raises:
        ValueError: ``record`` names a root other than its bucket's, or a field no warehouse row holds.
    """
    fields = dict(record)
    root = fields.pop("root_uri", None)
    bucket = fields.setdefault("bucket", root.removeprefix("s3://") if root else fields["id"])
    if root is not None and root != f"s3://{bucket}":
        raise ValueError(f"a warehouse's root is its bucket's, s3://{bucket}, never {root}")
    if (profile := fields.pop("delete_profile", None)) is not None:
        fields |= {"delete_mode": profile.get("mode"), "trash_grace_days": profile.get("grace_days")}
    if project is not None:
        fields.setdefault("project", project)
    fields.setdefault("created_at", datetime.now(UTC))
    if unknown := set(fields) - {"id", "project", "bucket", "created_at", *_WAREHOUSE_DEFAULTS}:
        raise ValueError(f"no warehouse row holds {sorted(unknown)}")
    return {**_WAREHOUSE_DEFAULTS, **fields}


def _upsert(connection: psycopg.Connection, table: str, row: Mapping[str, Any]) -> None:
    """Hold ``row`` whole as the row of ``table`` its id names, every column it names replaced."""
    columns = [sql.Identifier(name) for name in row]
    connection.execute(
        sql.SQL("INSERT INTO {table} ({columns}) VALUES ({values}) ON CONFLICT (id) DO UPDATE SET {replaced}").format(
            table=sql.Identifier(SCHEMA, table),
            columns=sql.SQL(", ").join(columns),
            values=sql.SQL(", ").join(sql.Placeholder(name) for name in row),
            replaced=sql.SQL(", ").join(sql.SQL("{column} = excluded.{column}").format(column=column) for column in columns),
        ),
        dict(row),
    )


def put_warehouse(database_url: str, record: Mapping[str, Any]) -> None:
    """Hold ``record`` as the warehouse ``record["id"]``'s row in the catalog's database at ``database_url``, replacing
    any, with its project's row put first where none stands: a warehouse names a project that stands, as the door that
    registers one checks.

    Raises:
        ValueError: ``record`` names no project, a root other than its bucket's, or a field no warehouse row holds.
    """
    fields = _warehouse_fields(record)
    if "project" not in fields:
        raise ValueError(f"the warehouse {fields['id']} names no project")
    row = {**{name: value for name, value in fields.items() if name != "primary"}, "is_primary": fields["primary"]}
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(sql.SQL("INSERT INTO {} (id) VALUES (%s) ON CONFLICT DO NOTHING").format(sql.Identifier(SCHEMA, "projects")), (fields["project"],))
        _upsert(connection, "warehouses", row)


def read_warehouse(database_url: str, warehouse_id: str) -> WarehouseRecord | None:
    """The warehouse ``warehouse_id``'s row in the catalog's database at ``database_url``, standing or deleted with its
    bucket kept, or ``None`` where none is held."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(SCHEMA, "warehouses")), (warehouse_id,)).fetchone()
    return None if row is None else warehouse_record(WarehouseRow(**row))


def warehouse(record: Mapping[str, Any]) -> WarehouseRecord:
    """``record`` as the warehouse record its row reads as, with what a test did not name filled in: a bucket named as the
    warehouse and the project ``acme``."""
    return WarehouseRecord.model_validate(_warehouse_fields(record, project="acme"))


def put_project(database_url: str, record: Mapping[str, Any]) -> None:
    """Hold ``record`` as the project ``record["id"]``'s row in the catalog's database at ``database_url``, replacing any.

    Raises:
        ValueError: ``record`` names a field no project row holds.
    """
    if unknown := set(record) - {"id", "created_at", *_PROJECT_DEFAULTS}:
        raise ValueError(f"no project row holds {sorted(unknown)}")
    with psycopg.connect(database_url, autocommit=True) as connection:
        _upsert(connection, "projects", {**_PROJECT_DEFAULTS, "created_at": datetime.now(UTC), **record})


def read_project(database_url: str, project_id: str) -> ProjectRecord | None:
    """The project ``project_id``'s row in the catalog's database at ``database_url``, a delete of it started or not, or
    ``None`` where none stands."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(SCHEMA, "projects")), (project_id,)).fetchone()
    return None if row is None else project_record(ProjectRow(**row))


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


def put_protection(database_url: str, object_uuid: str, *, kind: Literal["table", "namespace"], armed_by: str) -> None:
    """Hold the ``kind`` object ``object_uuid`` names as protected, armed by ``armed_by``, the row the catalog's database at
    ``database_url`` keeps for it, replacing any."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.governed_objects (object_uuid, kind, protected, protected_by) VALUES (%s, %s, true, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (object_uuid) DO UPDATE SET kind = excluded.kind, protected = true, protected_by = excluded.protected_by",
            (object_uuid, kind, armed_by),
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
