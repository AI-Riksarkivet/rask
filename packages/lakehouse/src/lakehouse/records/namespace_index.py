"""The namespaces that exist, read from the `__manifest` index of each root.

A namespace is one row of its root's index (`lance_docs/ns_catalog/catalog/dir/index.md`, Manifest Table Schema). Grants
are held on the `rask.uuid` in the row's properties, so a grant on a uuid that no index records is on a namespace that
does not exist. A caller that revokes on that ground opens the index on a session of its own
(`lance_session.fresh_session`), since a shared one can answer from an old copy. Every call here blocks.
"""

import json
from collections.abc import Iterable

import lance
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id
from lakehouse.naming import uuid_of
from lakehouse.records.control_prefixes import NAMESPACE_INDEX
from lakehouse.storage.objectfs import is_lance_dataset_root
from lakehouse.storage.options import StorageOptions


__all__ = ["RecordedNamespaces", "open_index", "recorded_namespaces"]

_COLUMNS = ["object_id", "object_type", "metadata"]


class RecordedNamespaces(BaseModel):
    """The namespaces some indexes record."""

    model_config = ConfigDict(frozen=True)

    #: Each namespace's catalog id, by its uuid.
    by_uuid: dict[str, str] = Field(default_factory=dict)
    #: The catalog ids of the namespaces that carry no uuid. While there is one, a uuid missing from `by_uuid` may be its.
    unidentified: list[str] = Field(default_factory=list)


def recorded_namespaces(roots: Iterable[str], storage_options: StorageOptions, *, session: lance.Session) -> RecordedNamespaces:
    """Every namespace the indexes at `roots` record; a root without an index records none.

    Raises:
        OSError: The store did not answer, or refused a read.
        ValueError: Lance refused to open or read an index.
        RuntimeError: Lance failed otherwise.
    """
    by_uuid: dict[str, str] = {}
    unidentified: list[str] = []
    for root in roots:
        for name, metadata in _namespace_rows(root.rstrip("/"), storage_options, session=session):
            if (uuid := _uuid_in(metadata)) is None:
                unidentified.append(name)
            else:
                by_uuid[uuid] = name
    return RecordedNamespaces(by_uuid=by_uuid, unidentified=sorted(unidentified))


def open_index(root: str, storage_options: StorageOptions, *, session: lance.Session) -> lance.LanceDataset | None:
    """The index of `root`, or `None` when no namespace was ever created there.

    Raises:
        OSError: The store did not answer, or refused a read.
        ValueError: Lance refused the open.
        RuntimeError: Lance failed otherwise.
    """
    index = f"{root}/{NAMESPACE_INDEX}"
    try:
        return open_dataset(index, storage_options=storage_options.in_clear(), session=session)
    except OSError, ValueError, RuntimeError:
        # Callers revoke the grants of what no index records, so an index that does not open is absent only when the store
        # says that it has no versions.
        if is_lance_dataset_root(index, storage_options):
            raise
        return None


def _namespace_rows(root: str, storage_options: StorageOptions, *, session: lance.Session) -> list[tuple[str, str | None]]:
    """Each namespace row of the root's index, as its catalog id and its `metadata`."""
    if (index := open_index(root, storage_options, session=session)) is None:
        return []
    rows = index.to_table(columns=_COLUMNS, filter="object_type = 'namespace'").to_pylist()
    return [(catalog_id(str(row["object_id"])), row.get("metadata")) for row in rows if row.get("object_id")]


def _uuid_in(metadata: str | None) -> str | None:
    """The uuid in a row's `metadata`, or `None` when it has none or is not a JSON object."""
    try:
        properties = json.loads(metadata or "{}")
    except ValueError:
        return None
    return uuid_of(properties)
