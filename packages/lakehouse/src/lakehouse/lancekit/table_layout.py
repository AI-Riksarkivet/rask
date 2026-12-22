"""Which of a table's objects a writer may put, which no vended credential may write, and which are the table's own.

A writer stages everything a commit needs, and only the catalog puts the final manifest, which is what commits a version.
The layout is `lance_docs/lance/format/table/layout.md`. Nothing is granted under `_blobs/` or `_bt/`, because the catalog
refuses commits that turn on the features that use them.
"""

from collections.abc import Iterable
from typing import Final

from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER


__all__ = [
    "BRANCH_STAGING_GLOB",
    "FINAL_MANIFEST_GLOB",
    "REFS_GLOB",
    "VERSIONS_DIR",
    "WRITER_PUT_GLOBS",
    "are_the_tables_own",
]


_DATA_DIR: Final = "data"

#: The directory that makes a prefix a Lance dataset.
VERSIONS_DIR: Final = "_versions"

#: What a writer may put, relative to the table's root or to a branch's `tree/<branch>`.
WRITER_PUT_GLOBS: Final = (f"{_DATA_DIR}/*", "_versions/*.manifest-*", "_transactions/*", "_deletions/*", "_indices/*")

#: Every branch's files. The table's own write credential covers them, because a stock client writes a branch with it.
BRANCH_STAGING_GLOB: Final = f"{BRANCH_CONTAINER}/*"

#: A final manifest at any depth. Deny it explicitly: `_versions/*.manifest-*` also matches
#: `<n>.manifest-<uuid>.manifest`, which Lance reads as a final manifest, and `tree/*` covers each branch's `_versions/`.
FINAL_MANIFEST_GLOB: Final = "*.manifest"

#: Every tag and branch pointer. A tag keeps its version from cleanup, so whoever writes one could keep data that an
#: erasure removes, and whoever deletes one could release a version under a hold.
REFS_GLOB: Final = "_refs/*"


def are_the_tables_own(names: Iterable[str], *, laid_out: bool) -> bool:
    """Whether the objects at a table's location, named relative to it, are the table's to destroy.

    A directory the catalog laid out (``laid_out``, ``<namespace root>/<table uuid>``) is its table's whatever it holds: a
    write that failed before its manifest leaves data files there and no `_versions/`. A registered location is a path its
    registrar gave, so only a dataset in it shows that the objects are the table's.
    """
    return laid_out or any(name.split("/")[0] == VERSIONS_DIR for name in names)
