"""Control-root records and rows of the catalog's database a test puts in place before the door it drives runs, and one
it reads back.

Each write is whole and unconditional, which no door's is: a door creates a record on its absence and changes it on
its ETag, and a row in a transaction that locks it, so these stand for the state an earlier request left, never for a
request.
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
    "claim_attempt": None,
    "claim_since": None,
    "held_by": None,
    "held_since": None,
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


def project_being_created(database_url: str, record: Mapping[str, Any]) -> psycopg.Connection:
    """A connection whose open transaction holds ``record`` as the project ``record["id"]``'s row, as a create's
    transaction holds it while the project's grants are written; the caller commits it, or closes it to roll it back.

    Raises:
        ValueError: ``record`` names a field no project row holds.
    """
    if unknown := set(record) - {"id", "created_at", *_PROJECT_DEFAULTS}:
        raise ValueError(f"no project row holds {sorted(unknown)}")
    connection = psycopg.connect(database_url)
    _upsert(connection, "projects", {**_PROJECT_DEFAULTS, "created_at": datetime.now(UTC), **record})
    return connection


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
    ``database_url`` keeps for it. A table's row a door made keeps the location it holds; one seeded here holds a place
    of its own, under its uuid, laid out by the catalog."""
    held = {"name": object_uuid, "claimed_path": claimed_path(f"s3://seeded/{object_uuid}"), "catalog_laid_out": True} if kind == "table" else {}
    _put_row(database_url, object_uuid, {"kind": kind, "protected": True, "protected_by": armed_by}, inserted_only=held)


def read_policy(database_url: str, kind: str, key: str) -> maintenance_policies.PolicyRecord | None:
    """The maintenance policy the catalog's database at ``database_url`` keeps for the ``kind`` object ``key``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"SELECT kind, key, name, location, buckets, settings, set_by, set_at FROM {SCHEMA}.maintenance_policies"  # noqa: S608 — the schema is a constant
            " WHERE kind = %s AND key = %s",
            (kind, key),
        ).fetchone()
    return None if row is None else maintenance_policies.policy_record(maintenance_policies.PolicyRow(**row))


def put_cadence_stamp(database_url: str, record: dict[str, Any] | maintenance_policies.PolicyRecord, *, table_uuid: str, uri: str, at: datetime) -> None:
    """Hold ``at`` as the cadence stamp of the dataset ``uri`` of the table ``table_uuid`` under the policy ``record``,
    the row the catalog's database at ``database_url`` keeps for it, replacing any."""
    held = policy(record)
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.cadence_stamps (object_uuid, dataset, policy, maintained_at) VALUES (%s, %s, %s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (object_uuid, dataset) DO UPDATE SET policy = excluded.policy, maintained_at = excluded.maintained_at",
            (table_uuid, uri, f"{held.kind}:{held.key}", at),
        )


def read_cadence_stamp(database_url: str, *, table_uuid: str, uri: str) -> tuple[str, datetime] | None:
    """The policy and the time of the cadence stamp the catalog's database at ``database_url`` keeps for the dataset
    ``uri`` of the table ``table_uuid``, or ``None``."""
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            f"SELECT policy, maintained_at FROM {SCHEMA}.cadence_stamps WHERE object_uuid = %s AND dataset = %s",  # noqa: S608 — the schema is a constant
            (table_uuid, uri),
        ).fetchone()
    return None if row is None else (row[0], row[1])


def put_trash(database_url: str, object_uuid: str, *, name: str, kind: Literal["table", "namespace"] = "table", **columns: Any) -> None:  # noqa: ANN401 — a column's value
    """Hold the ``kind`` object ``object_uuid`` names as dropped under ``name``, the row the catalog's database at
    ``database_url`` keeps for it, replacing any: dropped now and restorable for a week, unless ``columns`` (the row's
    own, such as ``deadline``, ``location``, ``released_at`` or ``residue``) say otherwise. A table's row a door made keeps
    the location it holds; one seeded here holds its ``location``, under the name it was dropped as, laid out by the
    catalog."""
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
    """Point the trash record ``object_uuid`` names at ``location``, the place its row holds left as it is: a record no
    door writes, which names a place its own row does not hold."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.governed_objects SET location = %s WHERE object_uuid = %s", (location, object_uuid))  # noqa: S608 — the schema is a constant


def put_table(database_url: str, table_uuid: str, *, name: str, location: str, laid_out: bool = True, **columns: Any) -> None:  # noqa: ANN401 — a column's value
    """Hold ``location`` for the live table ``table_uuid`` under the canonical ``name``, the row a create (``laid_out``)
    or a register leaves in the catalog's database at ``database_url``, replacing any; ``columns`` are the row's own,
    such as ``owed_step``."""
    row = {"kind": "table", "name": name, "claimed_path": claimed_path(location), "catalog_laid_out": laid_out} | columns
    _put_row(database_url, table_uuid, row)


def put_data_directory(database_url: str, table_uuid: str, directory: str) -> None:
    """Hold the data ``directory`` for the table ``table_uuid``, whose row the catalog's database at ``database_url``
    already keeps, as a write registering it there leaves it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.data_directories (path, object_uuid) VALUES (%s, %s)",  # noqa: S608 — the schema is a constant
            (claimed_path(directory), table_uuid),
        )


def put_base_record(database_url: str, location: str, entries: list[RecordedBase]) -> None:
    """Keep ``entries`` in the base record of the table rooted at ``location``, as a write registering them leaves it,
    writing the record first where none stands."""
    key = claimed_path(location)
    with psycopg.connect(database_url, autocommit=True) as connection, connection.transaction():
        connection.execute(f"INSERT INTO {SCHEMA}.base_records (location) VALUES (%s) ON CONFLICT DO NOTHING", (key,))  # noqa: S608 — the schema is a constant
        for entry in entries:
            row = entry.model_dump(mode="json")
            connection.execute(
                f"INSERT INTO {SCHEMA}.base_entries (location, path, store, is_dataset_root, role, name, origin, source_table, tag, version, branch) "  # noqa: S608 — the schema is a constant
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    key,
                    row["path"],
                    row["store"],
                    row["is_dataset_root"],
                    row["role"],
                    row["name"],
                    row["origin"],
                    row["source_table"],
                    row["tag"],
                    row["version"],
                    row["branch"],
                ),
            )


def end_base_record(database_url: str, location: str) -> None:
    """Delete the base record of the table rooted at ``location``, its entries with it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.base_records WHERE location = %s", (claimed_path(location),))  # noqa: S608 — the schema is a constant


def base_record_locations(database_url: str) -> list[str]:
    """The locations the catalog's database at ``database_url`` keeps a base record for, in order."""
    with psycopg.connect(database_url) as connection:
        return [str(found[0]) for found in connection.execute(f"SELECT location FROM {SCHEMA}.base_records ORDER BY location").fetchall()]  # noqa: S608 — the schema is a constant


def data_directory_holder(database_url: str, directory: str) -> str | None:
    """The uuid of the table the catalog's database at ``database_url`` holds the data ``directory`` for, or ``None``."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT object_uuid FROM {SCHEMA}.data_directories WHERE path = %s",  # noqa: S608 — the schema is a constant
            (claimed_path(directory),),
        ).fetchone()
    return None if found is None else str(found[0])


def _put_row(database_url: str, object_uuid: str, row: dict[str, Any], *, inserted_only: dict[str, Any] | None = None) -> None:
    """Write ``row`` as the object's row, replacing those of its columns a row already holds; ``inserted_only`` are
    columns written only where no row stands yet."""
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
    """The row the catalog's database at ``database_url`` keeps for the table ``table_uuid``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s AND kind = 'table'", (table_uuid,)).fetchone()  # noqa: S608 — the schema is a constant
    return _table_row(found)


def table_at(database_url: str, location: str) -> TableRow | None:
    """The row of the table holding ``location`` in the catalog's database at ``database_url``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE claimed_path = %s", (claimed_path(location),)).fetchone()  # noqa: S608 — the schema is a constant
    return _table_row(found)


def tables(database_url: str) -> list[TableRow]:
    """Every table's row the catalog's database at ``database_url`` keeps, dropped or not, ordered by its uuid."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE kind = 'table' ORDER BY object_uuid").fetchall()  # noqa: S608 — the schema is a constant
    return [row for row in map(_table_row, found) if row is not None]


def owed_tables(database_url: str) -> list[str]:
    """The uuids of the live tables a change of their name is owed on, in the catalog's database at ``database_url``."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT object_uuid FROM {SCHEMA}.governed_objects WHERE kind = 'table' AND owed_step IS NOT NULL AND dropped_at IS NULL"  # noqa: S608 — the schema is a constant
        ).fetchall()
    return [str(each[0]) for each in found]


def owe_table_step(database_url: str, table_uuid: str, *, step: str, by: str) -> None:
    """Owe ``step`` on the live table ``table_uuid``'s row for the request ``by``, as a door under way leaves it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.governed_objects SET owed_step = %s, owed_by = %s, owed_since = clock_timestamp(), revision = revision + 1"  # noqa: S608 — the schema is a constant
            " WHERE object_uuid = %s AND kind = 'table' AND dropped_at IS NULL",
            (step, by, table_uuid),
        )


def age_table_step(database_url: str, table_uuid: str, *, by: timedelta) -> None:
    """Move the step owed on the live table ``table_uuid`` ``by`` into the past, past the lease a stopped request is given."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.governed_objects SET owed_since = owed_since - %s WHERE object_uuid = %s", (by, table_uuid))  # noqa: S608 — the schema is a constant


def age_trash(database_url: str, object_uuid: str, *, by: timedelta) -> None:
    """Move the drop of the object ``object_uuid`` names ``by`` into the past, its deadline and any owed step with it: the
    row a drop made that long ago holds, where a test cannot wait a grace period or a lease out."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.governed_objects SET dropped_at = dropped_at - %(by)s, deadline = deadline - %(by)s,"  # noqa: S608 — the schema is a constant
            " owed_since = owed_since - %(by)s WHERE object_uuid = %(uuid)s",
            {"by": by, "uuid": object_uuid},
        )


def end_trash(database_url: str, object_uuid: str) -> None:
    """Delete the row of the object ``object_uuid`` names, as the catalog's ending of a trashed object does last."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.governed_objects WHERE object_uuid = %s", (object_uuid,))  # noqa: S608 — the schema is a constant


def object_row(database_url: str, object_uuid: str) -> dict[str, Any] | None:
    """The row the catalog's database at ``database_url`` keeps for the object ``object_uuid`` names, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s", (object_uuid,)).fetchone()  # noqa: S608 — the schema is a constant


def read_trash(database_url: str, object_uuid: str) -> dict[str, Any] | None:
    """The row the catalog's database at ``database_url`` keeps for the object ``object_uuid`` names while the trash holds
    it, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT * FROM {SCHEMA}.governed_objects WHERE object_uuid = %s AND dropped_at IS NOT NULL",  # noqa: S608 — the schema is a constant
            (object_uuid,),
        ).fetchone()


def trashed(database_url: str) -> list[dict[str, Any]]:
    """Every row of an object the trash holds, in the order of the names they were dropped under."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT * FROM {SCHEMA}.governed_objects WHERE dropped_at IS NOT NULL ORDER BY dropped_as, object_uuid"  # noqa: S608 — the schema is a constant
        ).fetchall()


def clone_endings(database_url: str) -> list[tuple[str, str]]:
    """Each clone's ending standing in the catalog's database at ``database_url``, as the finish door addresses it (its
    location's digest and its filing token), oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT digest, filing FROM {SCHEMA}.clone_endings ORDER BY filed_at, digest, filing").fetchall()  # noqa: S608 — the schema is a constant
    return [(digest, filing) for digest, filing in found]


def clone_ending_stands_at(database_url: str, location: str) -> bool:
    """Whether a clone's ending stands at ``location`` in the catalog's database at ``database_url``."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT 1 FROM {SCHEMA}.clone_endings WHERE digest = %s", (location_digest(location),)).fetchone()  # noqa: S608 — the schema is a constant
    return found is not None


def age_clone_ending(database_url: str, *, by: timedelta) -> None:
    """Move every clone ending's filing, and the instant a finish took it over, ``by`` into the past."""
    with psycopg.connect(database_url) as connection:
        connection.execute(
            f"UPDATE {SCHEMA}.clone_endings SET filed_at = filed_at - %s, finishing_since = finishing_since - %s",  # noqa: S608 — the schema is a constant
            (by, by),
        )


def label_definitions(database_url: str, project: str) -> list[str]:
    """The names of the labels ``project`` defines in the catalog's database at ``database_url``, ordered."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT name FROM {SCHEMA}.label_definitions WHERE project = %s ORDER BY name", (project,)).fetchall()  # noqa: S608 — the schema is a constant
    return [name for (name,) in found]


def put_label(database_url: str, object_uuid: str, *, project: str, name: str, kind: Literal["table", "namespace"], object_name: str) -> None:
    """Attach the marker ``name`` of ``project`` to the object ``object_uuid`` in the catalog's database at
    ``database_url``, as no door would: the definition is written where the project defines none, and a namespace's row
    where it holds none, as a bare one; a table's row stands already."""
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
    """Every label row in the catalog's database at ``database_url``: its object's uuid, its definition's name (``None``
    for a row no definition holds) and its value, ordered."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT l.object_uuid::text, d.name, l.value FROM {SCHEMA}.labels l LEFT JOIN {SCHEMA}.label_definitions d ON d.id = l.definition ORDER BY 1, 2"  # noqa: S608 — the schema is a constant
        ).fetchall()
    return [(object_uuid, name, value) for object_uuid, name, value in found]


def put_erasure_obligation(database_url: str, obligation_id: str, *, table_uuid: str, table_name: str, location: str, deadline: datetime) -> None:
    """Record the open obligation ``obligation_id`` on the table ``table_uuid`` at ``location``, named ``table_name`` and
    due at ``deadline``, in the catalog's database at ``database_url``, as the erasure door records one."""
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
    """Schedule the release ``release_id`` of ``refs`` on the table ``table_uuid`` at ``location``, due at ``due_at``, in
    the catalog's database at ``database_url``, with the released obligation it is kept under, as a verification leaves
    them; ``claimed_by`` holds it for a tick since now on the database's clock."""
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
    """The release ``release_id`` as its row holds it in the catalog's database at ``database_url``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.erasure_releases WHERE obligation = %s", (release_id,)).fetchone()  # noqa: S608 — the schema is a constant


def age_erasure_release_claim(database_url: str, release_id: str, *, by: timedelta) -> None:
    """Move the instant the tick holding the release ``release_id`` claimed it ``by`` into the past."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.erasure_releases SET claimed_since = claimed_since - %s WHERE obligation = %s", (by, release_id))  # noqa: S608 — the schema is a constant


def erasure_obligation(database_url: str, obligation_id: str) -> dict[str, Any] | None:
    """The obligation ``obligation_id`` as its row holds it in the catalog's database at ``database_url``, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(f"SELECT * FROM {SCHEMA}.erasure_obligations WHERE id = %s", (obligation_id,)).fetchone()  # noqa: S608 — the schema is a constant


def put_due(database_url: str, record: DueRecord) -> None:
    """Hold ``record`` as its table's due row in the catalog's database at ``database_url``, replacing any."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.maintenance_due (object_uuid, due) VALUES (%s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (object_uuid) DO UPDATE SET due = excluded.due",
            (record.uuid, Jsonb(record.model_dump(mode="json"))),
        )


def read_due(database_url: str, table_uuid: str) -> DueRecord | None:
    """The due record the catalog's database at ``database_url`` keeps for the table ``table_uuid``, or ``None``."""
    with psycopg.connect(database_url) as connection:
        row = connection.execute(f"SELECT due FROM {SCHEMA}.maintenance_due WHERE object_uuid = %s", (table_uuid,)).fetchone()  # noqa: S608 — the schema is a constant
    return None if row is None else DueRecord.model_validate(row[0])


def take_away(database_url: str) -> None:
    """Have the database at ``database_url`` refuse every new connection, as a database taken away does, its sessions
    ended. Asked from the server's own database, since the server refuses it on a session of the database it takes away."""
    name = str(conninfo_to_dict(database_url)["dbname"])
    with psycopg.connect(make_conninfo(database_url, dbname="postgres"), autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(sql.Identifier(name)))
        owner.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))


def give_back(database_url: str) -> None:
    """Have the database at ``database_url`` take connections again, after :func:`take_away`."""
    name = str(conninfo_to_dict(database_url)["dbname"])
    with psycopg.connect(make_conninfo(database_url, dbname="postgres"), autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(name)))


def put_commit_author(database_url: str, table_uuid: str, *, transaction_uuid: str, version: int, author: str, manifest: str | None, ref: str = "") -> None:
    """Hold ``author`` as the caller the commit of ``transaction_uuid`` at ``version`` was recorded for, in the catalog's
    database at ``database_url``, as a door before its finalize records one."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.commit_authors (table_uuid, transaction_uuid, version, ref, author, manifest)"  # noqa: S608 — the schema is a constant
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (table_uuid, transaction_uuid, version, ref, author, manifest),
        )


def commit_marks(database_url: str, table_uuid: str) -> dict[str, int]:
    """The table ``table_uuid``'s commit marks, by ref, as the catalog's database at ``database_url`` holds them."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT ref, version FROM {SCHEMA}.commit_marks WHERE table_uuid = %s", (table_uuid,)).fetchall()  # noqa: S608 — the schema is a constant
    return {ref: int(version) for ref, version in found}


def put_commit_mark(database_url: str, table_uuid: str, *, ref: str, version: int) -> None:
    """Hold ``version`` as the table ``table_uuid``'s mark of ``ref``, replacing any, in the catalog's database at
    ``database_url``."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.commit_marks (table_uuid, ref, version) VALUES (%s, %s, %s)"  # noqa: S608 — the schema is a constant
            " ON CONFLICT (table_uuid, ref) DO UPDATE SET version = excluded.version",
            (table_uuid, ref, version),
        )


def commit_filings(database_url: str) -> list[tuple[str, str]]:
    """Every door's filing of a commit it was about to make, as its table's uuid and the location it names, oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(f"SELECT table_uuid, location FROM {SCHEMA}.commit_pending ORDER BY filed_at, filing").fetchall()  # noqa: S608 — the schema is a constant
    return [(str(table_uuid), location) for table_uuid, location in found]


def committed_file_transactions(database_url: str, table_uuid: str) -> list[str]:
    """The transactions whose added files the catalog's database at ``database_url`` records for the table ``table_uuid``."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT DISTINCT transaction_uuid FROM {SCHEMA}.committed_files WHERE table_uuid = %s ORDER BY 1",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [str(transaction) for (transaction,) in found]


def commit_author(database_url: str, table_uuid: str, *, transaction_uuid: str, version: int) -> dict[str, Any] | None:
    """The author row of the commit of ``transaction_uuid`` at ``version`` of the table ``table_uuid`` (its ``author``,
    ``ref`` and ``manifest``), as the catalog's database at ``database_url`` holds it, or ``None``."""
    with psycopg.connect(database_url) as connection, connection.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"SELECT author, ref, manifest FROM {SCHEMA}.commit_authors WHERE table_uuid = %s AND transaction_uuid = %s AND version = %s",  # noqa: S608 — the schema is a constant
            (table_uuid, transaction_uuid, version),
        ).fetchone()


def commit_authors_of(database_url: str, table_uuid: str) -> list[tuple[str, int]]:
    """Every author row the table ``table_uuid`` holds, as its transaction's uuid and version, in version order."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT transaction_uuid, version FROM {SCHEMA}.commit_authors WHERE table_uuid = %s ORDER BY version, transaction_uuid",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [(str(transaction), int(version)) for transaction, version in found]


def live_commit_turn(database_url: str, table_uuid: str, *, ref: str = "") -> str | None:
    """The token of the turn the ref ``ref`` (``""`` for main) of the table ``table_uuid`` holds now, judged on the
    database's clock, or ``None`` where none is live."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT token FROM {SCHEMA}.commit_turns WHERE table_uuid = %s AND ref = %s AND expires_at > clock_timestamp()",  # noqa: S608 — the schema is a constant
            (table_uuid, ref),
        ).fetchone()
    return None if found is None else str(found[0])


def put_history_hold(database_url: str, table_uuid: str, *, work: str) -> None:
    """Hold the history of the table ``table_uuid``, whose row the catalog's database at ``database_url`` keeps, for
    ``work`` for fifteen minutes from the database's clock, as another request's live take leaves it."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            f"INSERT INTO {SCHEMA}.history_holds (token, table_uuid, work, held_by, expires_at)"  # noqa: S608 — the schema is a constant
            " VALUES (gen_random_uuid(), %s, %s, 'seeded', clock_timestamp() + interval '15 minutes')",
            (table_uuid, work),
        )


def end_history_holds(database_url: str, table_uuid: str) -> None:
    """End every hold of the table ``table_uuid``'s history, as each holder's release does."""
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(f"DELETE FROM {SCHEMA}.history_holds WHERE table_uuid = %s", (table_uuid,))  # noqa: S608 — the schema is a constant


def history_holds(database_url: str, table_uuid: str) -> list[tuple[str, timedelta]]:
    """Each hold of the table ``table_uuid``'s history, as its work and how long it is held from its take, oldest first."""
    with psycopg.connect(database_url) as connection:
        found = connection.execute(
            f"SELECT work, expires_at - taken_at FROM {SCHEMA}.history_holds WHERE table_uuid = %s ORDER BY taken_at, token",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchall()
    return [(work, held) for work, held in found]
