"""The relation (`can_*`) each route asks OpenFGA for.

Which roles hold a relation, and how they are inherited, is the model's (`lakehouse/governed/auth/model.fga`). A route no
table here names is refused for every caller.
"""

from collections.abc import Mapping, Sequence
from typing import Final

from lance_namespace import InternalError

from catalog.api.read_actions import DATA_READ_ACTIONS, META_READ_ACTIONS
from catalog.core import write_judge
from lakehouse.governed import fga_ids


__all__ = [
    "BATCH_OWNER_OPS",
    "BATCH_PATHS",
    "CLASSIFYING_DOOR",
    "CLASSIFY_RELATION",
    "CREATE_ON_PARENT_SUFFIXES",
    "DECLARED_GRANTS_SUFFIX",
    "FGA_TYPE",
    "GRANT_SUFFIXES",
    "JUDGED_RESOURCES",
    "LISTING_BATCH",
    "MOST_TABLES_IN_A_BATCH",
    "OVERRIDE_DESCENDANT_PROTECTION_RELATION",
    "OWNER_SUFFIX_RELATION",
    "READ_RELATIONS",
    "REGISTER_RELATION",
    "REVOKE_SUFFIX",
    "ROOT_READ_SUFFIXES",
    "SKIP_RECOVERY_WINDOW_RELATION",
    "STAGED_OPERATION_RELATION",
    "TENANT_HELD",
    "TRANSACTION_SUFFIXES",
    "TRASH_DOORS",
    "UNIDENTIFIED_TABLE_ESTATE_VERB",
    "UNIDENTIFIED_TABLE_RUNG",
    "UUID_KEYED",
    "VEND_TIER_RUNGS",
    "WAREHOUSE_NAME_SUFFIXES",
    "WRITER_SUFFIX_RELATION",
    "action_relation",
    "create_parent_rung",
    "moves_namespace",
    "register_warehouse_rung",
    "rename_landing_rung",
    "rename_relation",
    "resource_for",
    "route_suffix",
    "undeclared_door",
]


#: The resources the router's guard authorizes. A transaction's id begins with its table's name, on which it is
#: authorized; a classification's id is the label itself.
_RESOURCES: tuple[str, ...] = ("namespace", "table", "materialized_view", "transaction", "classification")

#: The list of the grants git's declaration made on an object.
DECLARED_GRANTS_SUFFIX: Final = "access/declared"


FGA_TYPE: Final[frozendict[str, str]] = frozendict(
    {
        "namespace": "namespace",
        "table": "table",
        "materialized_view": "materialized_view",
        "classification": "classification",
    }
)


#: The relations of a route that only reads. The path does not tell: `access/list` ends in "list" and discloses who holds
#: access.
READ_RELATIONS: Final = frozenset({"can_get_metadata", "can_read_data", "can_read"})


#: What a `GET` asks at a path whose other method sets what it reads.
_READ_AT_A_SET_DOOR: Final = frozendict({("table", "protection"): "can_get_metadata", ("namespace", "protection"): "can_get_metadata"})


#: The routes that make a new object, authorized on its parent.
CREATE_ON_PARENT_SUFFIXES: Final[frozendict[str, frozenset[str]]] = frozendict(
    {
        "table": frozenset({"create", "declare", "register"}),
        "namespace": frozenset({"create"}),
        "materialized_view": frozenset({"create"}),
    }
)


#: What the routes ask that change or destroy an object, or disclose who holds access to it. Matched on the whole suffix,
#: so that `index/{index_name}/drop` does not ask what `drop` asks. Several relations are held by the same roles and named
#: apart so that the audit trail, which records the relation, tells the acts apart.
OWNER_SUFFIX_RELATION: Final[frozendict[str, frozendict[str, str]]] = frozendict(
    {
        "table": frozendict(
            {
                "drop": "can_drop",
                "deregister": "can_deregister",
                # Within its namespace; `rename_relation` answers for a rename into another.
                "rename": "can_drop",
                "restore": "can_restore",
                "branches/create": "can_create_branch",
                # Deletion protection does not cover a branch, so this relation is the only guard of its history.
                "branches/delete": "can_drop",
                "branches/restore": "can_drop",
                "tags/create": "can_create_tag",
                "tags/update": "can_update_tag",
                # A tag keeps its version from cleanup, so removing one can end that version as `version/delete` does.
                "tags/delete": "can_drop",
                "version/delete": "can_drop",
                # A retention policy deletes versions over time.
                "policy/set": "can_drop",
                "policy/delete": "can_drop",
                # `list`, `check` and `graph` disclose who holds access; `my-permissions` tells the caller only about itself.
                "access/list": "can_review_access",
                "access/check": "can_review_access",
                "access/my-permissions": "can_get_metadata",
                "access/graph": "can_review_access",
                "maintenance/preview": "can_drop",
                "maintenance/run": "can_drop",
                # Removes Lance's automatic cleanup keys, and changes no row and no version.
                "maintenance/disarm": "can_maintain",
                # Destroys the history of every branch, and the tags that kept it.
                "erasure": "can_drop",
                # The step of the job that does the erasure. The catalog reads storage itself, so nothing rests on the
                # caller's word.
                "erasure/{obligation_id}/verify": "can_maintain",
                "protection": "can_set_protection",
                "labels/set": "can_label",
                "labels/remove": "can_label",
                "undrop": "can_drop",
                "contract/set": "can_set_contract",
                "contract/delete": "can_set_contract",
            }
        ),
        "namespace": frozendict(
            {
                "drop": "can_delete",
                "undrop": "can_delete",
                "protection": "can_set_protection",
                "labels/set": "can_label",
                "labels/remove": "can_label",
                "policy/set": "can_delete",
                "policy/delete": "can_delete",
                "access/list": "can_review_access",
                "access/check": "can_review_access",
                # Managed access takes the right to grant from owners, so a writer must not be able to switch it off.
                "managed-access/set": "can_set_managed_access",
                # It explains to a caller why it may not grant here, so whoever sees the namespace may read it.
                "managed-access/describe": "can_get_metadata",
                "access/my-permissions": "can_get_metadata",
                "access/graph": "can_review_access",
                "grants": "can_review_access",
                # `route_guard` also admits the declaring identity, which holds no relation here.
                DECLARED_GRANTS_SUFFIX: "can_read_assignments",
            }
        ),
    }
)


#: What a rename into another namespace asks on the table. The table takes its grants along: leaving a managed namespace
#: would give its owner back the right to grant that managed access took.
_MOVE_RELATION: Final = "can_move"


#: What such a rename asks on the namespace the table enters: under managed access, only a caller with grant authority
#: there may bring grants in.
_ACCEPT_MOVED_TABLE_RELATION: Final = "can_accept_moved_table"


def moves_namespace(source: Sequence[str], destination: Sequence[str]) -> bool:
    """Whether a rename of table `source` to `destination` takes it into another namespace."""
    return tuple(source[:-1]) != tuple(destination[:-1])


def rename_relation(source: Sequence[str], destination: Sequence[str]) -> str:
    """The relation a rename of table `source` to `destination` asks on the source."""
    return _MOVE_RELATION if moves_namespace(source, destination) else OWNER_SUFFIX_RELATION["table"]["rename"]


def rename_landing_rung(source: Sequence[str], destination: Sequence[str]) -> write_judge.Rung:
    """What a rename of table `source` to `destination` asks on the namespace it lands in; within its own, what a create asks."""
    relation = _ACCEPT_MOVED_TABLE_RELATION if moves_namespace(source, destination) else "can_create_table"
    return write_judge.Rung(relation=relation, on=write_judge.Named(kind="namespace", segments=tuple(destination[:-1])))


#: What the routes ask that write data, matched on the whole suffix; a `{name}` part stands for one path segment. There is
#: no default for a route not listed, or a new destructive one would be open to every writer.
WRITER_SUFFIX_RELATION: Final[frozendict[str, frozendict[str, str]]] = frozendict(
    {
        "table": frozendict(
            {
                **dict.fromkeys(
                    (
                        "insert",
                        "merge_insert",
                        "update",
                        "delete",
                        "add_columns",
                        "alter_columns",
                        "drop_columns",
                        "backfill_column",
                        "update_field_metadata",
                        "schema_metadata/update",
                        "create_index",
                        "create_scalar_index",
                        "index/{index_name}/drop",
                    ),
                    "can_write_data",
                ),
                # Held by a writer and by a maintainer. The staged operation then asks its own (`STAGED_OPERATION_RELATION`).
                "version/create": "can_create_version",
            }
        ),
        "materialized_view": frozendict({"refresh": "can_refresh"}),
    }
)


#: Grants and revokes ask by the relation their body names (`grant_authority`), so no table here lists them.
REVOKE_SUFFIX: Final = "access/revoke"
GRANT_SUFFIXES = frozenset({"access/grant", REVOKE_SUFFIX})


#: The routes with no `{id}`, whose body names the tables.
BATCH_PATHS = frozenset({"/v1/table/version/batch-create", "/v1/table/batch-commit"})


#: The operations of a batch that ask another relation than `can_write_data`, by their key in the body.
BATCH_OWNER_OPS: Final[frozendict[str, str]] = frozendict({"deregister_table": "can_deregister"})


#: The path prefixes the router's guard authorizes. It asks nothing for a path under another prefix, so any signed-in
#: caller could use a route there.
_MOUNTS: Final = ("/management/v1", "/v1")


def resource_for(path: str) -> str | None:
    """The resource in `_RESOURCES` that `path` addresses, or `None` for a path the guard asks nothing about."""
    for mount in _MOUNTS:
        for resource in _RESOURCES:
            if path.startswith(f"{mount}/{resource}/"):
                return resource
    return None


#: The only actions allowed on the root namespace, which no OpenFGA object stands for. `list` and `table/list` check each
#: item they return; `describe` and `exists` reveal nothing a grant guards.
ROOT_READ_SUFFIXES: Final = frozenset({"list", "table/list", "describe", "exists"})


def route_suffix(path: str, resource: str, object_id: str) -> str:
    """The part of `path` after the `{id}`, such as `version/create`; empty, which is refused, where nothing matches."""
    clean = path.rstrip("/")
    for mount in _MOUNTS:
        prefix = f"{mount}/{resource}/{object_id}/"
        if clean.startswith(prefix):
            return clean.removeprefix(prefix)
    return ""


#: The types whose OpenFGA object id is the uuid the catalog gives them, where the others' is their name.
UUID_KEYED: Final = frozenset({"table", "namespace"})


#: The routes that act on what was dropped under the name before what stands there now.
TRASH_DOORS: Final = frozenset({"undrop", "tasks"})


def _declared_relation(declared: Mapping[str, str], suffix: str) -> str | None:
    """The relation `declared` names for `suffix`; a `{name}` part of a declared suffix matches one non-empty segment."""
    if suffix in declared:
        return declared[suffix]
    parts = suffix.split("/")
    for pattern, relation in declared.items():
        segments = pattern.split("/")
        if len(segments) == len(parts) and all(
            segment == part or (segment.startswith("{") and segment.endswith("}") and part != "") for segment, part in zip(segments, parts, strict=True)
        ):
            return relation
    return None


def undeclared_door(fga_type: str, suffix: str) -> InternalError:
    """The refusal of a route no table here names.

    It is an internal error, since only a served route reaches this and no grant would admit the caller.
    """
    return InternalError(f"{fga_type} declares no rung for {suffix!r}, so no caller may reach it")


def action_relation(fga_type: str, suffix: str, *, method: str) -> str:
    """The relation a route asks on the object it names; `create_parent_rung` answers for a create.

    A read is known by the last segment of its suffix, any other route by the whole.

    Raises:
        InternalError: No table here names the route.
    """
    if method == "GET" and (relation := _READ_AT_A_SET_DOOR.get((fga_type, suffix))) is not None:
        return relation
    if (relation := _declared_relation(OWNER_SUFFIX_RELATION.get(fga_type, {}), suffix)) is not None:
        return relation
    action = suffix.rsplit("/", 1)[-1]
    if fga_type == "namespace" and (action in META_READ_ACTIONS or action in DATA_READ_ACTIONS):
        return "can_get_metadata"
    if fga_type == "materialized_view":
        if action in DATA_READ_ACTIONS:
            return "can_read"
        if action in META_READ_ACTIONS:
            return "can_get_metadata"
    if fga_type == "table":
        if action in DATA_READ_ACTIONS:
            return "can_read_data"
        if action in META_READ_ACTIONS:
            return "can_get_metadata"
    if (relation := _declared_relation(WRITER_SUFFIX_RELATION.get(fga_type, {}), suffix)) is not None:
        return relation
    raise undeclared_door(fga_type, suffix)


#: What a create asks on its parent; `can_create_table` for a resource not listed.
_CREATE_RELATIONS: Final = frozendict({"namespace": "can_create_namespace", "materialized_view": "can_create_materialized_view"})

#: What a drop with `purge=true` also asks while the warehouse keeps a recovery window. The window is the warehouse
#: owner's policy, which a caller who may drop the object may not switch off.
SKIP_RECOVERY_WINDOW_RELATION: Final = "can_skip_recovery_window"

#: What a cascading drop with `force=true` also asks when an object beneath is protected, since the protection may be
#: another owner's.
OVERRIDE_DESCENDANT_PROTECTION_RELATION: Final = "can_override_descendant_protection"

#: What registering a table asks on its parent and on its warehouse, more than a create does: it attaches bytes that are
#: already in storage.
REGISTER_RELATION: Final = "can_register_table"


def create_parent_rung(resource: str, id_segments: list[str], *, suffix: str) -> write_judge.Rung | None:
    """What a create asks, on the namespace or warehouse above the new object; `None` for an id with nothing above it."""
    if len(id_segments) < 2:
        return None
    relation = REGISTER_RELATION if resource == "table" and suffix == "register" else _CREATE_RELATIONS.get(resource, "can_create_table")
    return write_judge.Rung(relation=relation, on=write_judge.Named(kind="namespace", segments=tuple(id_segments[:-1])))


def register_warehouse_rung(id_segments: list[str]) -> write_judge.Rung:
    """What a register asks on its warehouse, beside `create_parent_rung`: the files may lie anywhere in its bucket."""
    return write_judge.Rung(relation=REGISTER_RELATION, on=fga_ids.warehouse_object(id_segments[0]))


TRANSACTION_SUFFIXES: Final = frozenset({"describe", "alter"})


#: What each credential that can write storage asks. The write tier reaches the table's data files. The maintain tier
#: reaches everything under the table, its versions and tags included, so it could commit past the catalog: only the
#: platform's own maintenance identity holds its relation.
VEND_TIER_RUNGS: Final[frozendict[str, str]] = frozendict({"write": "can_write_data", "maintain": "can_vend_maintain"})


#: The resources whose writes the write judge decides.
JUDGED_RESOURCES: Final = frozenset({"table", "materialized_view"})


#: The route that asks `CLASSIFY_RELATION`, and not the right to write, for a body that only labels columns.
CLASSIFYING_DOOR: Final = "update_field_metadata"


CLASSIFY_RELATION: Final = "can_classify"


#: What a deregister asks, the one route that may act on a table no uuid identifies: it deletes no byte.
UNIDENTIFIED_TABLE_RUNG: Final = "can_deregister"


#: What is asked on the estate root to deregister such a table.
UNIDENTIFIED_TABLE_ESTATE_VERB: Final = "can_deregister_unidentified_table"


#: What the namespace routes serve on a warehouse, a namespace id of one segment.
WAREHOUSE_NAME_SUFFIXES: Final = frozenset({"list", "table/list", "describe", "exists", "access/my-permissions"})


#: The most tables one batch request may name. The guard resolves every one before it answers, for any signed-in caller.
MOST_TABLES_IN_A_BATCH: Final = 100


#: How many objects of a listing one batch check asks about.
LISTING_BATCH: Final = 100


#: The types that belong to a project, on which only that project's roles, and estate-wide ones, may be granted.
TENANT_HELD = frozenset({"namespace", "table", "materialized_view", "warehouse", "project"})


#: What a commit a client staged itself asks, by its Lance operation: the same as the catalog's own route for it, so that
#: staging is no way around that route. `require_staged_operation` answers for a table's first version.
STAGED_OPERATION_RELATION: Final[frozendict[str, str]] = frozendict(
    {
        **dict.fromkeys(("Append", "Delete", "Update", "Merge", "Project", "CreateIndex", "DataReplacement", "DataOverlay", "UpdateConfig"), "can_write_data"),
        "Restore": "can_restore",
        "Rewrite": "can_maintain",
        "ReserveFragments": "can_maintain",
        "Overwrite": "can_drop",
    }
)


#: What a staged `CreateIndex` asks that only adds segments to indices the table has, of the same name, fields and type, as
#: Lance's `optimize_indices` does. A maintainer may commit it as well as a writer.
INDEX_UPDATE_RELATION: Final = "can_create_version"
