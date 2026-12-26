"""Rows of the catalog's database a test writes before the door it drives runs, and reads back after.

Every `database_url` is the superuser's. A write replaces the whole row with no lock and no check, so it stands for state
an earlier request left, never for a request.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from lakehouse.database import SCHEMA
from lakehouse.records import maintenance_policies
from lakehouse.records.base_registry import RecordedBase
from lakehouse.records.clone_sources import location_digest
from lakehouse.records.maintenance_due import DueRecord
from lakehouse.records.project_records import ProjectRecord, ProjectRow, project_record
from lakehouse.records.table_rows import TableRow, claimed_path
from lakehouse.records.warehouse_records import WarehouseRecord, WarehouseRow, warehouse_record


#: A project's columns and what each holds when a test does not name it.
_PROJECT_DEFAULTS: Final[Mapping[str, Any]] = {"created_by": None, "protected": False, "protected_by": None, "managed_by": None, "deleting_by": None}
#: The same for a warehouse, whose id, project and bucket are filled in by `_warehouse_fields`.
_WAREHOUSE_DEFAULTS: Final[Mapping[str, Any]] = {
    "endpoint": None,
    "delete_mode": None,
    "trash_grace_days": None,
    "status": "active",
    "protected": False,
    "protected_by": None,
    "managed_by": None,
    "deleted_at": None,
    "deleting_by": None,
    "claim_attempt": None,
    "claim_since": None,
    "held_by": None,
    "held_since": None,
}


def _warehouse_fields(record: Mapping[str, Any], *, project: str | None = None) -> dict[str, Any]:
    """`record` as every field of a warehouse's row. A bucket it does not name is called after the warehouse.

    Raises:
        ValueError: `record` names a root other than its bucket's, or a field no warehouse row holds.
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
    """Write `row` to `table`, replacing the columns it names where a row with its id exists."""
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
    """Write a warehouse's row, and its project's where that project has none.

    Raises:
        ValueError: `record` names no project, a root other than its bucket's, or a field no warehouse row holds.
    """
    fields = _warehouse_fields(record)
    if "project" not in fields:
        raise ValueError(f"the warehouse {fields['id']} names no project")
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(sql.SQL("INSERT INTO {} (id) VALUES (%s) ON CONFLICT DO NOTHING").format(sql.Identifier(SCHEMA, "projects")), (fields["project"],))
        _upsert(connection, "warehouses", fields)


def read_warehouse(database_url: str, warehouse_id: str) -> WarehouseRecord | None:
    """A warehouse's row, or None. A deleted warehouse whose bucket was kept still has one."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(SCHEMA, "warehouses")), (warehouse_id,)).fetchone()
    return None if row is None else warehouse_record(WarehouseRow(**row))


def warehouse(record: Mapping[str, Any]) -> WarehouseRecord:
    """`record` as the warehouse record its row reads as, in the project `acme` unless it names another."""
    return WarehouseRecord.model_validate(_warehouse_fields(record, project="acme"))


def put_project(database_url: str, record: Mapping[str, Any]) -> None:
    """Write a project's row.

    Raises:
        ValueError: `record` names a field no project row holds.
    """
    if unknown := set(record) - {"id", "created_at", *_PROJECT_DEFAULTS}:
        raise ValueError(f"no project row holds {sorted(unknown)}")
    with psycopg.connect(database_url, autocommit=True) as connection:
        _upsert(connection, "projects", {**_PROJECT_DEFAULTS, "created_at": datetime.now(UTC), **record})


def project_being_created(database_url: str, record: Mapping[str, Any]) -> psycopg.Connection:
    """A connection whose open transaction has written a project's row, as a create under way holds it.

    The caller commits it, or closes it to roll it back.

    Raises:
        ValueError: `record` names a field no project row holds.
    """
    if unknown := set(record) - {"id", "created_at", *_PROJECT_DEFAULTS}:
        raise ValueError(f"no project row holds {sorted(unknown)}")
    connection = psycopg.connect(database_url)
    _upsert(connection, "projects", {**_PROJECT_DEFAULTS, "created_at": datetime.now(UTC), **record})
    return connection


def read_project(database_url: str, project_id: str) -> ProjectRecord | None:
    """A project's row, or None. A project whose delete has started still has one."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(SCHEMA, "projects")), (project_id,)).fetchone()
    return None if row is None else project_record(ProjectRow(**row))


def policy(record: dict[str, Any] | maintenance_policies.PolicyRecord) -> maintenance_policies.PolicyRecord:
    """`record` validated as a maintenance policy."""
    return record if isinstance(record, maintenance_policies.PolicyRecord) else maintenance_policies.PolicyRecord.model_validate(record)


def put_policy(database_url: str, record: dict[str, Any] | maintenance_policies.PolicyRecord, *, set_by: str | None = None) -> None:
    """Write the maintenance policy of the object `record` names."""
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
    """Protect the object `object_uuid` from deletion, as `armed_by`.

    A table that has a row keeps its location; one that has none gets a row at a location made up from its uuid.
    """
    held = {"name": object_uuid, "claimed_path": claimed_path(f"s3://seeded/{object_uuid}"), "catalog_laid_out": True} if kind == "table" else {}
    _put_row(database_url, object_uuid, {"kind": kind, "protected": True, "protected_by": armed_by}, inserted_only=held)


def read_policy(database_url: str, kind: str, key: str) -> maintenance_policies.PolicyRecord | None:
    """The maintenance policy of the `kind` object `key`, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"SELECT kind, key, name, location, buckets, settings, set_by, set_at FROM {SCHEMA}.maintenance_policies"  # noqa: S608 — the schema is a constant
            " WHERE kind = %s AND key = %s",
            (kind, key),
        ).fetchone()
    return None if row is None else maintenance_policies.policy_record(maintenance_policies.PolicyRow(**row))


def put_cadence_stamp(database_url: str, record: dict[str, Any] | maintenance_policies.PolicyRecord, *, table_uuid: str, uri: str, at: datetime) -> None:
    """Record that the dataset `uri` of a table was last maintained `at`, under the policy `record`."""
    held = policy(record)
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.cadence_stamps (object_uuid, dataset, policy, maintained_at) VALUES (%s, %s, %s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (object_uuid, dataset) DO UPDATE SET policy = excluded.policy, maintained_at = excluded.maintained_at",
            (table_uuid, uri, f"{held.kind}:{held.key}", at),
        )


def read_cadence_stamp(database_url: str, *, table_uuid: str, uri: str) -> tuple[str, datetime] | None:
    """The policy and time a table's dataset `uri` was last maintained under, or None."""
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            f"SELECT policy, maintained_at FROM {SCHEMA}.cadence_stamps WHERE object_uuid = %s AND dataset = %s",  # noqa: S608 — the schema is a constant
            (table_uuid, uri),
        ).fetchone()
    return None if row is None else (row[0], row[1])


def put_trash(database_url: str, object_uuid: str, *, name: str, kind: Literal["table", "namespace"] = "table", **columns: Any) -> None:  # noqa: ANN401 — a column's value
    """Put the object `object_uuid` in the trash under `name`, dropped now and restorable for a week.

    `columns` sets the row's own columns over that, such as `deadline`, `location`, `released_at` or `residue`. A table
    that has a row keeps its name and location unless `columns` names a `location`.
    """
    now = datetime.now(UTC)
    row = {"kind": kind, "dropped_as": name, "dropped_at": now, "deadline": now + timedelta(days=7), "dropped_by": "dex~alice"} | columns
    held: dict[str, Any] = {}
    if kind == "table":
        location = columns.get("location") or f"s3://seeded/{object_uuid}"
        held = {"name": name, "claimed_path": claimed_path(str(location)), "catalog_laid_out": True}
        if "location" in columns:
            row, held = held | row, {}
    _put_row(database_url, object_uuid, row, inserted_only=held)


def refile_trash(database_url: str, object_uuid: str, *, location: str) -> None:
    """Make a trashed object's `location` differ from the place its row claims, which no door does."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.governed_objects SET location = %s WHERE object_uuid = %s", (location, object_uuid))  # noqa: S608 — the schema is a constant


def put_table(database_url: str, table_uuid: str, *, name: str, location: str, laid_out: bool = True, **columns: Any) -> None:  # noqa: ANN401 — a column's value
    """Write a live table's row, as a create leaves it, or a register when `laid_out` is False.

    `columns` sets the row's other columns, such as `owed_step`.
    """
    row = {"kind": "table", "name": name, "claimed_path": claimed_path(location), "catalog_laid_out": laid_out} | columns
    _put_row(database_url, table_uuid, row)


def put_data_directory(database_url: str, table_uuid: str, directory: str) -> None:
    """Register the data `directory` for a table that has a row, as a write does."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.data_directories (path, object_uuid) VALUES (%s, %s)",  # noqa: S608 — the schema is a constant
            (claimed_path(directory), table_uuid),
        )


def put_base_record(database_url: str, location: str, entries: list[RecordedBase]) -> None:
    """Add `entries` to the base record of the table at `location`, making the record where there is none."""
    key = claimed_path(location)
    with psycopg.connect(database_url, autocommit=True) as connection, connection.transaction():
        connection.execute(f"INSERT INTO {SCHEMA}.base_records (location) VALUES (%s) ON CONFLICT DO NOTHING", (key,))  # noqa: S608 — the schema is a constant
        for entry in entries:
            row = entry.model_dump(mode="json")
            connection.execute(
                f"INSERT INTO {SCHEMA}.base_entries (location, path, store, is_dataset_root, role, name, origin, source_table, version, branch) "  # noqa: S608 — the schema is a constant
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    key,
                    row["path"],
                    row["store"],
                    row["is_dataset_root"],
                    row["role"],
                    row["name"],
                    row["origin"],
                    row["source_table"],
                    row["version"],
                    row["branch"],
                ),
            )


def end_base_record(database_url: str, location: str) -> None:
    """Delete the base record of the table at `location` with its entries."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.base_records WHERE location = %s", (claimed_path(location),))  # noqa: S608 — the schema is a constant


def base_record_locations(database_url: str) -> list[str]:
    """The locations that have a base record, in order."""
    with psycopg.connect(database_url) as connection:
        return [str(found[0]) for found in connection.execute(f"SELECT location FROM {SCHEMA}.base_records ORDER BY location").fetchall()]  # noqa: S608 — the schema is a constant


def data_directory_holder(database_url: str, directory: str) -> str | None:
    """The uuid of the table the data `directory` is registered for, or None."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT object_uuid FROM {SCHEMA}.data_directories WHERE path = %s",  # noqa: S608 — the schema is a constant
            (claimed_path(directory),),
        ).fetchone()
    return None if found is None else str(found[0])


def _put_row(database_url: str, object_uuid: str, row: dict[str, Any], *, inserted_only: dict[str, Any] | None = None) -> None:
    """Write `row` over the object's row; the columns of `inserted_only` are written only when there is none yet."""
    written = {key: Jsonb(value) if isinstance(value, dict) else value for key, value in ({**(inserted_only or {}), **row}).items()}
    names = [sql.Identifier(each) for each in written]
    statement = sql.SQL("INSERT INTO {table} (object_uuid, {names}) VALUES (%s, {values}) ON CONFLICT (object_uuid) DO UPDATE SET {updates}").format(
        table=sql.Identifier(SCHEMA, "governed_objects"),
        names=sql.SQL(", ").join(names),
        values=sql.SQL(", ").join(sql.Placeholder() for _ in names),
        updates=sql.SQL(", ").join(sql.SQL("{0} = excluded.{0}").format(sql.Identifier(each)) for each in row),
    )
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(statement, (object_uuid, *written.values()))


def _table_row(found: dict[str, Any] | None) -> TableRow | None:
    if found is None:
        return None
    return TableRow(
        uuid=str(found["object_uuid"]),
        name=found["name"],
        path=found["claimed_path"],
        catalog_laid_out=found["catalog_laid_out"],
        revision=found["revision"],
        dropped=found["dropped_at"] is not None,
        residue=found["residue"],
        owed_step=found["owed_step"],
        owed_by=found["owed_by"],
    )


def read_table(database_url: str, table_uuid: str) -> TableRow | None:
    """A table's row, dropped or not, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s AND kind = 'table'", (table_uuid,)).fetchone()  # noqa: S608 — the schema is a constant
    return _table_row(found)


def table_at(database_url: str, location: str) -> TableRow | None:
    """The row of the table that holds `location`, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE claimed_path = %s", (claimed_path(location),)).fetchone()  # noqa: S608 — the schema is a constant
    return _table_row(found)


def tables(database_url: str) -> list[TableRow]:
    """Every table's row, dropped or not, ordered by uuid."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE kind = 'table' ORDER BY object_uuid").fetchall()  # noqa: S608 — the schema is a constant
    return [row for row in map(_table_row, found) if row is not None]


def owed_tables(database_url: str) -> list[str]:
    """The uuids of the live tables whose change of name is still owed."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT object_uuid FROM {SCHEMA}.governed_objects WHERE kind = 'table' AND owed_step IS NOT NULL AND dropped_at IS NULL"  # noqa: S608 — the schema is a constant
        ).fetchall()
    return [str(each[0]) for each in found]


def owe_table_step(database_url: str, table_uuid: str, *, step: str, by: str) -> None:
    """Mark `step` as owed on a live table by the request `by`, as a door under way does."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.governed_objects SET owed_step = %s, owed_by = %s, owed_since = clock_timestamp(), revision = revision + 1"  # noqa: S608 — the schema is a constant
            " WHERE object_uuid = %s AND kind = 'table' AND dropped_at IS NULL",
            (step, by, table_uuid),
        )


def age_table_step(database_url: str, table_uuid: str, *, by: timedelta) -> None:
    """Move the step owed on a table `by` into the past, to end the lease of the request that owes it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.governed_objects SET owed_since = owed_since - %s WHERE object_uuid = %s", (by, table_uuid))  # noqa: S608 — the schema is a constant


def age_trash(database_url: str, object_uuid: str, *, by: timedelta) -> None:
    """Move an object's drop `by` into the past, its deadline and any owed step with it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.governed_objects SET dropped_at = dropped_at - %(by)s, deadline = deadline - %(by)s,"  # noqa: S608 — the schema is a constant
            " owed_since = owed_since - %(by)s WHERE object_uuid = %(uuid)s",
            {"by": by, "uuid": object_uuid},
        )


def end_trash(database_url: str, object_uuid: str) -> None:
    """Delete an object's row, the last step of ending a trashed object."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.governed_objects WHERE object_uuid = %s", (object_uuid,))  # noqa: S608 — the schema is a constant


def object_row(database_url: str, object_uuid: str) -> dict[str, Any] | None:
    """A table's or a namespace's row, dropped or not, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s", (object_uuid,)).fetchone()  # noqa: S608 — the schema is a constant


def read_trash(database_url: str, object_uuid: str) -> dict[str, Any] | None:
    """An object's row while it is in the trash, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s AND dropped_at IS NOT NULL",  # noqa: S608 — the schema is a constant
            (object_uuid,),
        ).fetchone()


def trashed(database_url: str) -> list[dict[str, Any]]:
    """The row of every object in the trash, ordered by the name it was dropped under."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT * FROM {SCHEMA}.governed_objects WHERE dropped_at IS NOT NULL ORDER BY dropped_as, object_uuid"  # noqa: S608 — the schema is a constant
        ).fetchall()


def clone_endings(database_url: str) -> list[tuple[str, str]]:
    """Every unfinished clone ending, as the location digest and filing token the finish door takes, oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT digest, filing FROM {SCHEMA}.clone_endings ORDER BY filed_at, digest, filing").fetchall()  # noqa: S608 — the schema is a constant
    return [(digest, filing) for digest, filing in found]


def clone_ending_stands_at(database_url: str, location: str) -> bool:
    """Whether the clone at `location` has an unfinished ending."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT 1 FROM {SCHEMA}.clone_endings WHERE digest = %s", (location_digest(location),)).fetchone()  # noqa: S608 — the schema is a constant
    return found is not None


def age_clone_ending(database_url: str, *, by: timedelta) -> None:
    """Move every clone ending's filing, and the time a finish took it over, `by` into the past."""
    with psycopg.connect(database_url) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.clone_endings SET filed_at = filed_at - %s, finishing_since = finishing_since - %s",  # noqa: S608 — the schema is a constant
            (by, by),
        )


def label_definitions(database_url: str, project: str) -> list[str]:
    """The names of the labels `project` defines, ordered."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT name FROM {SCHEMA}.label_definitions WHERE project = %s ORDER BY name", (project,)).fetchall()  # noqa: S608 — the schema is a constant
    return [name for (name,) in found]


def put_label(database_url: str, object_uuid: str, *, project: str, name: str, kind: Literal["table", "namespace"], object_name: str) -> None:
    """Attach the marker label `name` to an object, defining it in `project` first if needed.

    A namespace without a row gets one; a table must have its row already.
    """
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.label_definitions (id, project, name, scope, kind) VALUES (gen_random_uuid(), %s, %s, ARRAY['namespace', 'table'], 'marker') "  # noqa: S608 — the schema is a constant
            "ON CONFLICT (project, name) DO NOTHING",
            (project, name),
        )
        if kind == "namespace":
            connection.execute(f"INSERT INTO {SCHEMA}.governed_objects (object_uuid, kind) VALUES (%s, 'namespace') ON CONFLICT DO NOTHING", (object_uuid,))  # noqa: S608 — the schema is a constant
        connection.execute(
            f"INSERT INTO {SCHEMA}.labels (object_uuid, definition, project, kind, object_name) "  # noqa: S608 — the schema is a constant
            f"SELECT %s, id, project, %s, %s FROM {SCHEMA}.label_definitions WHERE project = %s AND name = %s",
            (object_uuid, kind, object_name, project, name),
        )


def labels(database_url: str) -> list[tuple[str, str | None, str | None]]:
    """Every attached label as its object's uuid, its name (None where its definition is gone) and its value, ordered."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT l.object_uuid::text, d.name, l.value FROM {SCHEMA}.labels l LEFT JOIN {SCHEMA}.label_definitions d ON d.id = l.definition ORDER BY 1, 2"  # noqa: S608 — the schema is a constant
        ).fetchall()
    return [(object_uuid, name, value) for object_uuid, name, value in found]


def put_erasure_obligation(database_url: str, obligation_id: str, *, table_uuid: str, table_name: str, location: str, deadline: datetime) -> None:
    """Record an open erasure obligation on a table, due at `deadline`, as the erasure door does."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.erasure_obligations (id, table_uuid, table_name, location, predicate_digest, retain_days, refs, requested_by, "  # noqa: S608 — the schema is a constant
            "requested_at, deadline, state) VALUES (%s, %s, %s, %s, repeat('0', 64), 0, '{\"main\": 3}'::jsonb, 'user:dex~olivia', %s, %s, 'open')",
            (obligation_id, table_uuid, table_name, location, deadline - timedelta(days=30), deadline),
        )


def put_erasure_release(
    database_url: str,
    release_id: str,
    *,
    table_uuid: str,
    location: str,
    refs: list[str],
    due_at: datetime,
    claimed_by: str | None = None,
) -> None:
    """Schedule an erasure's release of `refs`, due at `due_at`, with the obligation it belongs to.

    `claimed_by` names a tick that has just claimed it.
    """
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.erasure_obligations (id, table_uuid, table_name, location, retain_days, refs, requested_by, requested_at, "  # noqa: S608 — the schema is a constant
            "deadline, state, released_at) VALUES (%s, %s, 'db$subjects', %s, 0, '{}'::jsonb, 'user:dex~alice', %s, %s, 'released', %s)",
            (release_id, table_uuid, location, due_at, due_at, due_at),
        )
        connection.execute(
            f"INSERT INTO {SCHEMA}.erasure_releases (obligation, table_uuid, table_name, location, requested_by, notified, refs, due_at, "  # noqa: S608 — the schema is a constant
            "claimed_by, claimed_since) VALUES (%s, %s, 'db$subjects', %s, 'user:dex~alice', ARRAY['user:dex~alice'], %s, %s, %s, "
            "CASE WHEN %s::text IS NULL THEN NULL ELSE clock_timestamp() END)",
            (release_id, table_uuid, location, refs, due_at, claimed_by, claimed_by),
        )


def erasure_release(database_url: str, release_id: str) -> dict[str, Any] | None:
    """An erasure release's row, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.erasure_releases WHERE obligation = %s", (release_id,)).fetchone()  # noqa: S608 — the schema is a constant


def age_erasure_release_claim(database_url: str, release_id: str, *, by: timedelta) -> None:
    """Move the time a tick claimed an erasure release `by` into the past."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.erasure_releases SET claimed_since = claimed_since - %s WHERE obligation = %s", (by, release_id))  # noqa: S608 — the schema is a constant


def erasure_obligation(database_url: str, obligation_id: str) -> dict[str, Any] | None:
    """An erasure obligation's row, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.erasure_obligations WHERE id = %s", (obligation_id,)).fetchone()  # noqa: S608 — the schema is a constant


def put_due(database_url: str, record: DueRecord) -> None:
    """Write a table's row in maintenance's due list."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.maintenance_due (object_uuid, due) VALUES (%s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (object_uuid) DO UPDATE SET due = excluded.due",
            (record.uuid, Jsonb(record.model_dump(mode="json"))),
        )


def read_due(database_url: str, table_uuid: str) -> DueRecord | None:
    """A table's record in maintenance's due list, or None."""
    with psycopg.connect(database_url) as connection:
        row = connection.execute(f"SELECT due FROM {SCHEMA}.maintenance_due WHERE object_uuid = %s", (table_uuid,)).fetchone()  # noqa: S608 — the schema is a constant
    return None if row is None else DueRecord.model_validate(row[0])


def take_away(database_url: str) -> None:
    """End every session of the database and refuse new ones, until `give_back`.

    It runs from the `postgres` database, because Postgres refuses it from a session of the database itself.
    """
    name = str(conninfo_to_dict(database_url)["dbname"])
    with psycopg.connect(make_conninfo(database_url, dbname="postgres"), autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(sql.Identifier(name)))
        owner.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))


def give_back(database_url: str) -> None:
    """Let the database take connections again after `take_away`."""
    name = str(conninfo_to_dict(database_url)["dbname"])
    with psycopg.connect(make_conninfo(database_url, dbname="postgres"), autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(name)))


def put_commit_author(database_url: str, table_uuid: str, *, transaction_uuid: str, version: int, author: str, manifest: str | None, ref: str = "") -> None:
    """Record `author` as the caller of a commit, as a door does before it finalizes the commit."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.commit_authors (table_uuid, transaction_uuid, version, ref, author, manifest)"  # noqa: S608 — the schema is a constant
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (table_uuid, transaction_uuid, version, ref, author, manifest),
        )


def put_provenance(database_url: str, table_uuid: str, *, author: str, version: int = 1, branch: str = "") -> None:
    """Record a commit by `author`, as the catalog does with the event it announces the commit by."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.provenance (table_uuid, ref, incarnation, version, operation, author, committed_at, inputs)"  # noqa: S608 — the schema is a constant
            " VALUES (%s, %s, %s, %s, 'insert_into_table', %s, now(), '[]')",
            (table_uuid, branch, branch, version, author),
        )
        connection.execute(
            f"INSERT INTO {SCHEMA}.provenance_tables (table_uuid, name)"  # noqa: S608 — the schema is a constant
            f" SELECT object_uuid, name FROM {SCHEMA}.governed_objects WHERE object_uuid = %s ON CONFLICT DO NOTHING",
            (table_uuid,),
        )


def commit_marks(database_url: str, table_uuid: str) -> dict[str, int]:
    """A table's commit marks: the version recorded for each ref."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT ref, version FROM {SCHEMA}.commit_marks WHERE table_uuid = %s", (table_uuid,)).fetchall()  # noqa: S608 — the schema is a constant
    return {ref: int(version) for ref, version in found}


def put_commit_mark(database_url: str, table_uuid: str, *, ref: str, version: int) -> None:
    """Set a table's commit mark of `ref` to `version`."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.commit_marks (table_uuid, ref, version) VALUES (%s, %s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (table_uuid, ref) DO UPDATE SET version = excluded.version",
            (table_uuid, ref, version),
        )


def commit_filings(database_url: str) -> list[tuple[str, str]]:
    """Every commit a door has filed and not settled, as its table's uuid and location, oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT table_uuid, location FROM {SCHEMA}.commit_pending ORDER BY filed_at, filing").fetchall()  # noqa: S608 — the schema is a constant
    return [(str(table_uuid), location) for table_uuid, location in found]


def committed_file_transactions(database_url: str, table_uuid: str) -> list[str]:
    """The transactions of a table whose added files are recorded."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT DISTINCT transaction_uuid FROM {SCHEMA}.committed_files WHERE table_uuid = %s ORDER BY 1",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [str(transaction) for (transaction,) in found]


def commit_author(database_url: str, table_uuid: str, *, transaction_uuid: str, version: int) -> dict[str, Any] | None:
    """The `author`, `ref` and `manifest` recorded for a commit, or None."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT author, ref, manifest FROM {SCHEMA}.commit_authors WHERE table_uuid = %s AND transaction_uuid = %s AND version = %s",  # noqa: S608 — the schema is a constant
            (table_uuid, transaction_uuid, version),
        ).fetchone()


def commit_authors_of(database_url: str, table_uuid: str) -> list[tuple[str, int]]:
    """The transaction uuid and version of every commit of a table with a recorded author, in version order."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT transaction_uuid, version FROM {SCHEMA}.commit_authors WHERE table_uuid = %s ORDER BY version, transaction_uuid",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [(str(transaction), int(version)) for transaction, version in found]


def live_commit_turn(database_url: str, table_uuid: str, *, ref: str = "") -> str | None:
    """The token of the commit turn now held on a table's `ref` ("" for main), or None. The database's clock decides."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT token FROM {SCHEMA}.commit_turns WHERE table_uuid = %s AND ref = %s AND expires_at > clock_timestamp()",  # noqa: S608 — the schema is a constant
            (table_uuid, ref),
        ).fetchone()
    return None if found is None else str(found[0])


def put_history_hold(database_url: str, table_uuid: str, *, work: str) -> None:
    """Hold a table's history for `work` for fifteen minutes, as another request would. The table must have a row."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.history_holds (token, table_uuid, work, held_by, expires_at)"  # noqa: S608 — the schema is a constant
            " VALUES (gen_random_uuid(), %s, %s, 'seeded', clock_timestamp() + interval '15 minutes')",
            (table_uuid, work),
        )


def end_history_holds(database_url: str, table_uuid: str) -> None:
    """End every hold of a table's history."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.history_holds WHERE table_uuid = %s", (table_uuid,))  # noqa: S608 — the schema is a constant


def history_holds(database_url: str, table_uuid: str) -> list[tuple[str, timedelta]]:
    """Each hold of a table's history, as its work and its length, oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT work, expires_at - taken_at FROM {SCHEMA}.history_holds WHERE table_uuid = %s ORDER BY taken_at, token",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [(work, held) for work, held in found]
