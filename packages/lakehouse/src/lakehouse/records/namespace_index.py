"""The namespaces a root's ``__manifest`` records, each by the uuid it carries: where a namespace stands.

A namespace is a row of its root's index and nothing else (``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table
Schema): the row's ``object_id`` is its name and its JSON ``metadata`` its properties, among them the ``rask.uuid`` its
create minted (ADR 0173 §6), which its grants are held by (``namespace:<uuid>``, ADR 0173 §8). So the uuids the indexes
of every root record are the namespaces that stand, and a grant on a uuid none of them records is held on a namespace
that does not. The catalog judges a revoke by this reading and maintenance's drift report finds ghosts by it, so the two
read one definition. Blocking IO.

A revoke justified by a namespace's absence from an index rests on this read, so its callers open the index on an
evidence session (``lance_session.fresh_session``), and a display of names on their process's shared one.
"""

import json
from collections.abc import Iterable

import lance
import pyarrow.fs as pafs
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id
from lakehouse.naming import uuid_of
from lakehouse.records.control_prefixes import NAMESPACE_INDEX
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions


__all__ = ["RecordedNamespaces", "open_index", "recorded_namespaces"]

_COLUMNS = ["object_id", "object_type", "metadata"]


class RecordedNamespaces(BaseModel):
    """The namespaces some indexes record: each one's name by the uuid it carries, and the names of those carrying none."""

    model_config = ConfigDict(frozen=True)

    #: Each namespace's catalog id, by the uuid its properties carry.
    by_uuid: dict[str, str] = Field(default_factory=dict)
    #: The catalog id of each namespace whose properties carry no uuid, which no door leaves: a reading holding one cannot
    #: say which uuid that namespace's grants are held by.
    unidentified: list[str] = Field(default_factory=list)


def recorded_namespaces(roots: Iterable[str], storage_options: StorageOptions, *, session: lance.Session) -> RecordedNamespaces:
    """Every namespace the indexes at ``roots`` record; a root holding no index records none.

    Raises:
        OSError: The store did not answer, or refused a read.
        ValueError: Lance refused the index's open or its read.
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
    """``root``'s index, opened on ``session``; ``None`` where no namespace was ever created at the root.

    Probed first, so a root holding no index answers ``None`` rather than an absent dataset's error.

    Raises:
        OSError: The store did not answer, or refused a read.
        ValueError: Lance refused the open.
        RuntimeError: Lance failed otherwise.
    """
    fs, base = fs_and_base(root, storage_options)
    if fs.get_file_info(f"{base}/{NAMESPACE_INDEX}/_versions").type != pafs.FileType.Directory:
        return None
    return open_dataset(f"{root}/{NAMESPACE_INDEX}", storage_options=storage_options.in_clear(), session=session)


def _namespace_rows(root: str, storage_options: StorageOptions, *, session: lance.Session) -> list[tuple[str, str | None]]:
    """Each namespace row of ``root``'s index, as its catalog id and its ``metadata``."""
    if (index := open_index(root, storage_options, session=session)) is None:
        return []
    rows = index.to_table(columns=_COLUMNS, filter="object_type = 'namespace'").to_pylist()
    return [(catalog_id(str(row["object_id"])), row.get("metadata")) for row in rows if row.get("object_id")]


def _uuid_in(metadata: str | None) -> str | None:
    """The uuid a namespace row's ``metadata`` carries, or ``None`` where it carries none or is not a JSON object."""
    try:
        properties = json.loads(metadata or "{}")
    except ValueError:
        return None
    return uuid_of(properties)
