"""Names shared across the estate: governed ids, control-plane ids, platform keys, and OpenLineage dataset names."""

import re
import uuid
from collections.abc import Mapping
from typing import Final


#: Joins the names of a table or namespace into its string id (`db$t`). No name may hold it, and it cannot be changed: a
#: Lance Namespace request that names no delimiter means `$` (`lance_docs/ns_catalog/spec.yaml`).
CATALOG_DELIMITER: Final = "$"


#: The prefix of every key only the platform writes: in metadata, table config, namespace properties, commit properties and
#: label names. Every door that takes a caller's keys must refuse it.
PLATFORM_PREFIX: Final = "rask."


#: The property DescribeTable and DescribeNamespace answer an object's uuid under. A caller cannot set it.
UUID_PROPERTY: Final = "rask.uuid"


def is_canonical_uuid(value: str) -> bool:
    """Whether `value` is a uuid in lower-case hex with hyphens. Two spellings of one uuid would make two keys."""
    try:
        return str(uuid.UUID(value)) == value
    except ValueError, TypeError, AttributeError:
        return False


def uuid_of(properties: object) -> str | None:
    """The uuid under `UUID_PROPERTY`, or `None` when there is no non-empty string there."""
    value = properties.get(UUID_PROPERTY) if isinstance(properties, Mapping) else None
    return value if isinstance(value, str) and value else None


#: Who a record or an audit entry names when no caller was verified. It is no user and no principal.
ANONYMOUS: Final = "anonymous"


#: The shape of a control-plane id (project, warehouse, bucket): 3 to 63 lower-case letters, digits and hyphens, with no
#: hyphen at either end. The id is also an S3 bucket name and an OpenFGA object id.
CONTROL_ID_PATTERN = r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"
#: Ends in `\Z` because `$` also matches before a trailing newline.
CONTROL_ID_RE = re.compile(rf"^{CONTROL_ID_PATTERN}\Z")


def is_safe_project(value: object) -> bool:
    """Whether `value` is a project id the control plane could have issued, and so safe in a path or a URI."""
    return isinstance(value, str) and CONTROL_ID_RE.fullmatch(value) is not None


#: The scheme of the namespace a catalog's tables have in OpenLineage, `lance-namespace://<host><prefix>`. The host keeps
#: two catalogs that both hold `acme$db$t` apart in one graph backend.
CATALOG_DATASET_SCHEME: Final = "lance-namespace"


def is_catalog_dataset_namespace(namespace: str) -> bool:
    """Whether `namespace` is a catalog's dataset namespace."""
    return namespace.startswith(f"{CATALOG_DATASET_SCHEME}://")


def location_identifier(location: str) -> tuple[str, str]:
    """The OpenLineage namespace and name of a storage location: `s3://<bucket>` and the key, or `file` and the path.

    OpenLineage's own clients split a path the same way (https://openlineage.io/docs/spec/naming), so an engine that reads
    a table by its location names the same dataset.
    """
    scheme, sep, rest = location.partition("://")
    if not sep:
        return "file", location
    if scheme == "file":
        return "file", rest
    authority, _, key = rest.partition("/")
    return f"{scheme}://{authority}", key


__all__ = [
    "ANONYMOUS",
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
