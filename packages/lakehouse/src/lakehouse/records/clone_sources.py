"""The Lance tags that keep the source versions registered shallow clones read (ADR 0198).

A shallow clone reads its source's data files, and nothing in the source says so. Registering a clone therefore tags the
version it reads, which exempts it from cleanup, and ending the clone deletes the tag. The tag also shows that a table
is still read: its bytes are not deleted while it has one. A writer cannot make such a tag, because no vended credential
can write under `_refs/` and the tag endpoints refuse every `rask.` tag.

Every function blocks on the store.
"""

import hashlib
import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Final

import lance
from pydantic import BaseModel, ConfigDict

from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.records.history_holds import HistoryWork, TableHistory
from lakehouse.storage import objectfs, stored_objects
from lakehouse.table_paths import store_place


if TYPE_CHECKING:
    from lakehouse.database import Database
    from lakehouse.storage.options import StorageOptions


__all__ = [
    "TAG_PREFIX",
    "CloneReference",
    "CloneSource",
    "CloneSourceGoneError",
    "ReadFromOutsideError",
    "clone_reference",
    "clones_reading",
    "delete_tag",
    "destroy_order",
    "location_digest",
    "release",
    "release_all",
    "tag_of",
    "take",
]


log = logging.getLogger(__name__)

#: The prefix of a clone's tag. The digest of the clone's location follows.
TAG_PREFIX: Final = "rask.clone."

#: Where Lance keeps a dataset's tags.
_TAGS_DIR: Final = "_refs/tags"
_TAG_SUFFIX: Final = ".json"


class CloneSourceGoneError(ValueError):
    """The source has already deleted the version that a clone reads."""


class ReadFromOutsideError[K](ValueError):
    """Tables to be deleted are read by registered clones that would stay."""

    def __init__(self, read: Mapping[K, set[str]]) -> None:
        super().__init__(f"{len(read)} table(s) are read by registered clones outside what is removed")
        #: The tags of the clones that would stay, by table.
        self.read = dict(read)


class CloneReference(BaseModel):
    """What a shallow clone reads, according to its first transaction."""

    model_config = ConfigDict(frozen=True)

    #: The source's directory as the clone's maker wrote it: the table's root, or `<root>/tree/<branch>` for a branch.
    path: str
    version: int
    #: The source's branch, or `None` for main.
    branch: str | None = None

    @property
    def root(self) -> str:
        """The source table's root."""
        path = self.path.rstrip("/")
        return path if self.branch is None else path.removesuffix(f"/{BRANCH_CONTAINER}/{self.branch}")


class CloneSource(BaseModel):
    """A version of a governed table that a registered clone reads."""

    model_config = ConfigDict(frozen=True)

    #: The table's location as the catalog records it, which is the spelling that Lance opens.
    location: str
    table_uuid: str
    #: The table's canonical id, for messages.
    table: str
    #: The table's identifier, split into its segments.
    segments: list[str]
    version: int
    branch: str | None = None


def location_digest(location: str) -> str:
    """The SHA-256 of the decoded location, so that both spellings of one location have the same digest."""
    return hashlib.sha256(decoded_path(location).encode()).hexdigest()


def tag_of(clone_location: str) -> str:
    """The tag that a clone has on each of its sources. Registering the same location again gives the same tag."""
    return f"{TAG_PREFIX}{location_digest(clone_location)}"


def clone_reference(clone: lance.LanceDataset) -> CloneReference | None:
    """What the dataset was cloned from, or `None` where it is not a shallow clone."""
    # A clone operation can only be a dataset's first, but its version is the source's number and need not be 1.
    # `version_refs()` lists the versions without reading their manifests.
    first = min(int(entry["version"]) for entry in clone.version_refs())
    transaction = clone.read_transaction(first)
    operation = transaction.operation if transaction is not None else None
    if not isinstance(operation, lance.LanceOperation.Clone) or not operation.is_shallow:
        return None
    # `ref_name` is the source's branch. `branch_name` is a branch that the operation itself creates.
    return CloneReference(path=operation.ref_path, version=operation.ref_version, branch=operation.ref_name or None)


def _reference(source: CloneSource) -> int | tuple[str, int]:
    """The source version as pylance's tag calls take it. Each branch numbers its versions on its own."""
    return (source.branch, source.version) if source.branch is not None else source.version


def _open(location: str, storage_options: StorageOptions) -> lance.LanceDataset:
    return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())


def _holds(dataset: lance.LanceDataset, source: CloneSource) -> bool:
    """Whether the source still has the version, on the branch the clone reads it from."""
    if source.branch is not None and source.branch not in dataset.branches.list():
        return False
    ref = dataset if source.branch is None else dataset.checkout_version((source.branch, None))
    return any(int(entry["version"]) == source.version for entry in ref.version_refs())


def take(source: CloneSource, *, clone_location: str, database: Database, storage_options: StorageOptions) -> None:
    """Tag the source version that a clone reads. Repeating the call changes nothing.

    The caller must hold the claim on the clone's location. A tag there on another version is then left over from an
    earlier clone, and is moved. The source's history is held meanwhile, so that no cleanup deletes the version between
    the check and the tag.

    Raises:
        CloneSourceGoneError: The source no longer has the version or its branch.
        lakehouse.records.history_holds.HistoryFencedError: A cleanup is at work on the source, or the source has been
            deleted. Nothing was written.
    """
    tag = tag_of(clone_location)
    dataset = _open(source.location, storage_options)
    history = TableHistory(database=database, table_uuid=source.table_uuid)
    with history.held(HistoryWork.REFS):
        held = dataset.tags.list().get(tag)
        if held is not None and (int(held["version"]), held.get("branch") or None) == (source.version, source.branch):
            return
        if not _holds(dataset, source):
            raise CloneSourceGoneError(f"version {source.version} of {source.table} is not retained")
        if held is None:
            dataset.tags.create(tag, _reference(source))
            log.info("clone_source_tagged", extra={"source": source.table, "clone": clone_location, "version": source.version, "branch": source.branch})
        else:
            dataset.tags.update(tag, _reference(source))
            log.warning("clone_source_retagged", extra={"source": source.table, "clone": clone_location, "from": held["version"], "to": source.version})


def release(source_location: str, *, clone_location: str, storage_options: StorageOptions) -> bool:
    """Delete a clone's tag on one source. True where there was one.

    Raises:
        OSError: The store did not answer.
        ValueError: The source exists and could not be opened, or its tag could not be deleted.
    """
    return delete_tag(source_location, tag_of(clone_location), storage_options=storage_options)


def delete_tag(source_location: str, tag: str, *, storage_options: StorageOptions) -> bool:
    """Delete a clone's tag by its name. True where there was one, false also where the source itself is gone.

    The source's history need not be held: at worst a cleanup that is under way keeps the version until the next one.

    Raises:
        OSError: The store did not answer.
        ValueError: The source exists and could not be opened, or the tag could not be deleted.
    """
    try:
        dataset = _open(source_location, storage_options)
    except OSError, ValueError:
        if objectfs.is_lance_dataset_root(store_place(source_location), storage_options):
            raise
        log.warning("clone_source_gone", extra={"source": source_location, "tag": tag})
        return False
    if tag not in dataset.tags.list():
        return False
    dataset.tags.delete(tag)
    log.info("clone_source_untagged", extra={"source": source_location, "tag": tag})
    return True


def release_all(source_locations: Iterable[str], *, clone_location: str, storage_options: StorageOptions) -> list[str]:
    """Delete a clone's tag on every source, and return the sources that had one.

    It stops at the first failure. Keep the record of the sources until this has succeeded, and call it again.

    Raises:
        OSError: The store did not answer.
        ValueError: A source exists and could not be opened, or its tag could not be deleted.
    """
    return [source for source in source_locations if release(source, clone_location=clone_location, storage_options=storage_options)]


def clones_reading(location: str, storage_options: StorageOptions) -> list[str]:
    """The tags of the registered clones that read the dataset at a location, in either spelling.

    Raises:
        OSError: The store refused, or did not answer, the listing.
    """
    listed = stored_objects.list_under(f"{store_place(location)}/{_TAGS_DIR}", storage_options)
    names = (stored.path.rsplit("/", 1)[-1] for stored in listed)
    return sorted(name.removesuffix(_TAG_SUFFIX) for name in names if name.startswith(TAG_PREFIX) and name.endswith(_TAG_SUFFIX))


def destroy_order[K](clone_tags: Mapping[K, str], carried: Mapping[K, set[str]]) -> list[K]:
    """The order to delete tables in, so that each comes after every clone that reads it.

    Args:
        clone_tags: The tables to delete, each with the tag it has on its sources if it is a clone (`tag_of`).
        carried: The clone tags on each table (`clones_reading`).

    Raises:
        ReadFromOutsideError: A clone that is not to be deleted reads one of the tables.
    """
    inside = set(clone_tags.values())
    if outside := {key: tags - inside for key, tags in carried.items() if tags - inside}:
        raise ReadFromOutsideError(outside)
    order: list[K] = []
    gone: set[str] = set()
    pending = list(clone_tags)
    while pending:
        ready = [key for key in pending if carried.get(key, set()) <= gone]
        if not ready:
            raise ValueError("the clones read each other in a cycle, which no clone can make")
        order.extend(ready)
        gone.update(clone_tags[key] for key in ready)
        pending = [key for key in pending if key not in ready]
    return order
