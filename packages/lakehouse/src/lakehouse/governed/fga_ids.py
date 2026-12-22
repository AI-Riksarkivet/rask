"""How principals, grantees, tables and other objects are named to OpenFGA, and which object ids it accepts.

A table's or namespace's grants are held by its uuid, never its name (ADR 0173): a table created again under a dropped
name gets a new uuid, so nothing granted on the old one reaches it.
"""

import unicodedata
from collections.abc import Collection
from typing import Final
from urllib.parse import unquote

from lance_namespace import InvalidInputError

from lakehouse.governed.fga_model import model_types
from lakehouse.governed.principal import Principal
from lakehouse.naming import CATALOG_DELIMITER


#: OpenFGA's typed wildcard: every user.
USER_WILDCARD: Final = "user:*"
#: The type a tuple migration's record names (`lakehouse.governed.auth.tuple_migrations`).
_TUPLE_MIGRATION: Final = "tuple_migration"


def user_object(subject: str) -> str:
    """The OpenFGA user a principal key is: `user:` and the key, percent-encoded. `subject_of` is the inverse.

    Raises:
        InvalidInputError: `subject` is not `<idp-id>~<subject>`. Nobody can authenticate as a bare name, so no tuple may
            name one.
    """
    try:
        return Principal.parse(subject).fga_user
    except ValueError as exc:
        raise InvalidInputError(f"{subject!r} is not a principal: {exc}") from exc


def subject_of(user_id: str) -> str:
    """The subject a `user` object's id (what follows `user:`) names: the inverse of `user_object`."""
    return unquote(user_id)


def grantee_object(grantee: str) -> str:
    """The OpenFGA user a grant names.

    `user:*` and an object of another type (`role:<id>#assignee`, `project:<id>`) pass as written. `user:<id>` is the
    encoded form the store hands back, so it is decoded and encoded again. Anything else must be a principal key.

    Raises:
        InvalidInputError: `grantee` names no principal, or is not spelled as OpenFGA takes a subject. OpenFGA's own
            refusal of it would be answered as an outage.
    """
    if grantee == USER_WILDCARD:
        return grantee
    kind, typed, rest = grantee.partition(":")
    if typed and kind != "user" and kind in model_types():
        if not _is_subject(grantee):
            raise InvalidInputError(f"{grantee[:128]!r} names no subject: one is '<type>:<id>' or '<type>:<id>#<relation>'")
        return grantee
    return user_object(subject_of(rest) if typed and kind == "user" else grantee)


def _is_subject(user: str) -> bool:
    """Whether OpenFGA accepts `user` as an object, a userset of one, or a type's wildcard."""
    head, userset, relation = user.partition("#")
    if userset:
        # A relation is spelled as an id is.
        return is_object_id(head) and is_object_id(f"relation:{relation}")
    return is_object_id(head) or head.endswith(":*")


def require_a_named_issuer(user: str, idp_ids: Collection[str]) -> str:
    """`user` as given, when its principal's idp id is one the deployment names, or it names no principal.

    Nobody can sign in under any other idp id, and an issuer configured under it later would hand the grant to whoever it
    names.

    Args:
        user: The OpenFGA user a grant writes, as `grantee_object` answers it.
        idp_ids: The deployment's idp ids (`OidcSettings.named_idp_ids`).

    Raises:
        InvalidInputError: The principal's idp id is not among `idp_ids`.
    """
    kind, typed, rest = user.partition(":")
    if kind != "user" or not typed or user == USER_WILDCARD or "#" in rest:
        return user
    try:
        principal = Principal.parse(subject_of(rest))
    except ValueError as exc:
        raise InvalidInputError(f"{subject_of(rest)!r} is not a principal: {exc}") from exc
    if principal.idp_id not in idp_ids:
        # Names only what the caller sent: a grantor is not told which issuers the deployment has.
        raise InvalidInputError(f"no issuer this deployment names gives the idp id {principal.idp_id!r}, so {principal.key!r} is nobody a grant can reach")
    return user


def is_object_id(obj: str) -> bool:
    """Whether OpenFGA (v1.18.3) accepts `obj` as an object id.

    Write applies the same grammar as Check, so no tuple can name an object this refuses, and "not granted" is its true
    answer. Ask before a batch: OpenFGA refuses the whole request for one object with a space or over 256 characters.
    """
    kind, _, identifier = obj.partition(":")
    return (
        2 <= len(obj) <= 256
        and bool(kind)
        and bool(identifier)
        and identifier != "*"
        and ":" not in identifier
        and "#" not in obj
        and " " not in obj
        and not any(unicodedata.category(char) == "Cc" for char in obj)
    )


def canonical_object_id(id_segments: list[str] | str) -> str:
    """The delimited id of a name (`a$b`), from its segments or from the joined string, which is returned unchanged."""
    if isinstance(id_segments, str):
        return id_segments
    return CATALOG_DELIMITER.join(id_segments)


def parent_namespace_id(table_id: list[str] | str) -> str | None:
    """The delimited id of a table's parent namespace, or `None` for a table at the root.

    Empty segments are dropped first, so `$` and a blank id read as the root, as `parse_identifier` reads them.
    """
    raw = table_id.split(CATALOG_DELIMITER) if isinstance(table_id, str) else table_id
    segments = [s for s in raw if s]
    if len(segments) <= 1:
        return None
    return canonical_object_id(segments[:-1])


def table_object(uuid: str) -> str:
    """The object a table's grants are held by: `table:<uuid>`, the uuid the catalog minted for it."""
    return f"table:{uuid}"


def namespace_object(uuid: str) -> str:
    """The object a namespace's grants are held by: `namespace:<uuid>`, its `rask.uuid`."""
    return f"namespace:{uuid}"


def object_of(kind: str, uuid: str) -> str:
    """The object the grants of a `namespace` or a table are held by; any other `kind` reads as a table."""
    return namespace_object(uuid) if kind == "namespace" else table_object(uuid)


def project_object(project_id: str) -> str:
    """The object a project's grants are held by: `project:<id>`."""
    return f"project:{project_id}"


def warehouse_object(warehouse_id: str) -> str:
    """The object a warehouse's grants are held by: `warehouse:<id>`."""
    return f"warehouse:{warehouse_id}"


def warehouse_id(obj: str) -> str:
    """The id of the warehouse `warehouse:<id>` names. `ValueError` for any other object."""
    kind, typed, identifier = obj.partition(":")
    if kind != "warehouse" or not typed or not identifier:
        raise ValueError(f"{obj!r} is not a warehouse's object")
    return identifier


def tuple_migration_object(migration_id: str) -> str:
    """The object a tuple migration's record names: `tuple_migration:<id>`."""
    return f"{_TUPLE_MIGRATION}:{migration_id}"


def tuple_migration_id(obj: str) -> str:
    """The id of the tuple migration `tuple_migration:<id>` names. `ValueError` for any other object."""
    kind, typed, migration_id = obj.partition(":")
    if kind != _TUPLE_MIGRATION or not typed or not migration_id:
        raise ValueError(f"{obj!r} is not a tuple migration's object")
    return migration_id


def addressed_object(fga_type: str, id_segments: list[str] | str) -> str:
    """`<type>:<delimited id>`: the object of a type that has no uuid, such as a transaction.

    For a table or namespace this is only a label of its name, for an audit record or a refusal. Its grants are held by
    `table_object` or `namespace_object`.
    """
    return f"{fga_type}:{canonical_object_id(id_segments)}"


def names_someone(user: str) -> bool:
    """Whether a tuple's `user` is a person or a group (`role:<id>#assignee`), whom a notifier can tell.

    Any other user is an edge between two objects.
    """
    return user.startswith("user:") or "#" in user


__all__ = [
    "USER_WILDCARD",
    "addressed_object",
    "canonical_object_id",
    "grantee_object",
    "is_object_id",
    "names_someone",
    "namespace_object",
    "object_of",
    "parent_namespace_id",
    "project_object",
    "subject_of",
    "table_object",
    "tuple_migration_id",
    "tuple_migration_object",
    "user_object",
    "warehouse_object",
]
