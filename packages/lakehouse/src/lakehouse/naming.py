"""Estate-wide naming: the delimiter governed ids join names with, the prefix of the keys the platform alone writes, the
property a table's uuid is held under, the shape a control-plane id has and the name a record gives who acted when no
caller was verified; and the lineage half, how a table's location and its OpenLineage dataset name map to each other
and which dataset namespaces name the world outside the catalog."""

import re
import uuid
from collections.abc import Mapping
from typing import Final


#: The delimiter that joins a table's or namespace's names into its string identifier (``db$t``). The Lance
#: Namespace spec fixes it: a request naming no delimiter uses ``$`` (``lance_docs/ns_catalog/spec.yaml:2314-2318``), so
#: no setting moves it ([[LH-526]]). Every parse site splits on it and every producer, pipeline and reader joins with it,
#: so the ids the catalog answers and the ids every client sends cannot drift apart, and the catalog refuses a request
#: naming another (``catalog.api.authz.request_reads.require_request_names``). No name holds it (ADR 0173 §4). It spells a table's catalog id and its lineage
#: Dataset name; a table's and a namespace's grants and records are held by their uuids (ADR 0173 §8).
CATALOG_DELIMITER: Final = "$"


#: The prefix of every key the platform alone writes, wherever a key lives: a schema's or a field's metadata, a table's
#: config, a namespace's properties, a commit's transaction properties, a label's name. Each door that takes a caller's
#: keys judges them by this one spelling.
PLATFORM_PREFIX: Final = "rask."


#: The read-only property DescribeTable and DescribeNamespace answer an object's uuid under (ADR 0173 §11). A namespace
#: keeps its own in its `__manifest` row's properties, which only its create writes and its undrop restores; a table's
#: is its row's, the row holding its location (``lakehouse.records.table_rows``). No door accepts a caller's ``rask.*``
#: property, so no caller sets or changes one. Every service that names an object by its uuid reads it, so it is declared
#: once.
UUID_PROPERTY: Final = "rask.uuid"


def is_canonical_uuid(value: str) -> bool:
    """Whether ``value`` is a uuid spelled as Lance mints a transaction's and the catalog mints an object's: lower-case hex
    in hyphenated groups. A stock client chooses its own transaction's uuid, and a key built from two spellings of one
    uuid would name two things."""
    try:
        return str(uuid.UUID(value)) == value
    except ValueError, TypeError, AttributeError:
        return False


def uuid_of(properties: object) -> str | None:
    """The uuid ``properties`` keeps under :data:`UUID_PROPERTY`, or ``None`` when it keeps no non-empty string there."""
    value = properties.get(UUID_PROPERTY) if isinstance(properties, Mapping) else None
    return value if isinstance(value, str) and value else None


#: Who the estate names where no caller was verified (a stack that authenticates nobody), in both of a caller's spellings:
#: the actor a record that always says who acted names (a trash entry's ``dropped_by``, a deletion protection's armer),
#: where a verified caller is the OpenFGA user it is ([[LH-608]]), and the subject the audit trail and a refusal name,
#: where a verified caller is its principal key (`lakehouse.governed.door_caller.caller_subject`). It names no user and
#: no principal, so a query by subject finds everything an unverified caller did, and nothing names a service that never
#: acted.
ANONYMOUS: Final = "anonymous"


#: The shape a control-plane id (project, warehouse, bucket) must have: DNS-safe — lowercase
#: alphanumeric plus hyphens, 3-63 characters, never starting or ending with a hyphen. It doubles as an
#: S3 bucket name, a registry filename and an OpenFGA object id, so the strictest of those wins.
#:
#: **Anchored with ``\Z``, not ``$``, and that is load-bearing.** Python's ``$`` also matches just BEFORE
#: a trailing newline, so ``"acme\n"`` satisfied a ``$``-anchored copy of this rule. That id then became a
#: registry filename AND an FGA object id — and OpenFGA rejects whitespace in the latter, so the registry
#: record landed and the tuple write failed: precisely the record-without-tuples drift Decision 1 exists to
#: prevent. Found 2026-08-04 in an adversarial review, live in two of the three copies of this pattern.
#:
#: It is ONE constant because it was three copies that had already diverged. A shape rule duplicated per
#: endpoint is a rule that holds until someone fixes one site.
#:
#: **IT LIVES IN THE PLATFORM BECAUSE THE ISSUER AND EVERY PRODUCER DECIDE WITH IT.** The catalog MINTS
#: against this rule; a producer downstream (`catalog.core.lineage_emit`, a client naming a project in its
#: lineage) CONSUMES with :func:`is_safe_project`. A looser consume rule admitting uppercase, underscores,
#: single characters or a trailing hyphen would pass ids those producers turn into an S3 key prefix, a Lance
#: dataset URI and a lineage namespace qualifier, and that the control plane could never have issued. The
#: rule a producer checks and the rule the issuer enforces cannot live in the issuer.
CONTROL_ID_PATTERN = r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
CONTROL_ID_RE = re.compile(rf"^{CONTROL_ID_PATTERN}\Z")


def is_safe_project(value: object) -> bool:
    """True iff ``value`` is a project id the control plane could have issued, and so path-safe.

    A ``project`` a consumer reads becomes an S3 key prefix, a Lance dataset URI and a lineage namespace qualifier, so
    anything outside the mint rule (traversal dots, separators, whitespace) is refused at the boundary, never repaired.
    It matches with ``fullmatch`` against the ``\\Z``-anchored :data:`CONTROL_ID_RE`: Python's ``$`` also matches before
    a trailing newline, so ``"acme\\n"`` would pass a ``$``-anchored copy. Measured before the consume rule was narrowed
    to the mint rule: all 93 projects registered on the deployed estate (2026-09-19) already satisfied it.
    """
    return isinstance(value, str) and CONTROL_ID_RE.fullmatch(value) is not None


#: The scheme of the namespace a catalog names its tables' OpenLineage datasets under ([[LH-553]]): the catalog's endpoint,
#: ``lance-namespace://<host><prefix>``, as OpenLineage names a catalog's tables by the catalog that serves them
#: (``unitycatalog://{host}``, ``hive://{host}:{port}``; https://openlineage.io/docs/spec/naming). Two estates holding
#: ``acme$db$t`` are then two datasets in one graph backend. The table's storage location rides the dataset's
#: ``symlinks`` facet, so an engine naming the table by its location (``s3://<bucket>`` and the key) names the same dataset.
CATALOG_DATASET_SCHEME: Final = "lance-namespace"


def is_catalog_dataset_namespace(namespace: str) -> bool:
    """Whether ``namespace`` is a catalog's dataset namespace (:data:`CATALOG_DATASET_SCHEME`)."""
    return namespace.startswith(f"{CATALOG_DATASET_SCHEME}://")


def location_identifier(location: str) -> tuple[str, str]:
    """The OpenLineage ``(namespace, name)`` a storage location is named by: ``s3://<bucket>`` and the key, or ``file`` and
    the absolute path (https://openlineage.io/docs/spec/naming, the S3 and local file system rows).

    The split OpenLineage's own clients make (``PathUtils.fromPath``), so an engine naming a table by its location names
    the identifier the catalog's ``symlinks`` facet carries.
    """
    scheme, sep, rest = location.partition("://")
    if not sep:
        return "file", location
    if scheme == "file":
        return "file", rest
    authority, _, key = rest.partition("/")
    return f"{scheme}://{authority}", key


__all__ = [
    "CATALOG_DATASET_SCHEME",
    "CATALOG_DELIMITER",
    "CONTROL_ID_PATTERN",
    "CONTROL_ID_RE",
    "PLATFORM_PREFIX",
    "UUID_PROPERTY",
    "is_canonical_uuid",
    "is_catalog_dataset_namespace",
    "is_safe_project",
    "location_identifier",
    "uuid_of",
]
