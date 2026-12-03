"""Where a branch's files live, and which branch names would land inside another branch's files ([[LH-203]]).

The format joins a branch name verbatim onto ``tree/``: `lance_docs/lance/format/table/branch_tag.md` § "Branch Dataset
Layout" puts a branch's files at ``{dataset_root}/tree/{branch_name}/`` and says the name is used "as is
to form the path, which means `/` would create a logical subdirectory". It also allows `_` in a segment
(§ "Branch Name", rule 5). Nothing in the format stops branch ``a/_versions`` from laying its files under
``tree/a/_versions/``, which is branch ``a``'s own version directory, or ``a/b`` from sitting inside
``tree/a/``. Lance treats whatever lies under a branch's directories as that branch's. Measured on
pylance 12.0.0:

* ``cleanup_old_versions`` through ``tree/a`` lists the manifests of ``a/_versions`` as ``a``'s own and
  deletes the ones below ``a``'s head; a cold read of ``a/_versions`` then fails ``Not found``;
* ``branches.delete("a/_versions")`` removes ``tree/a/_versions`` recursively, which is ``a``'s whole
  history, and ``a`` no longer opens;
* ``branches.delete("a")`` while ``a/b`` exists removes only the ref and leaves ``tree/a``'s manifests,
  transactions and data behind.

So the layout is a rule the estate keeps, and this module is that rule in one place: the catalog's
create, delete and vend doors and maintenance's reclaim all ask it.
"""

from collections.abc import Iterable
from typing import Final
from urllib.parse import quote


__all__ = [
    "BRANCH_CONTAINER",
    "BRANCH_FILE_DIRS",
    "branch_named_by",
    "branches_enclosing",
    "branches_inside",
    "is_mem_wal_dir",
    "lies_in_files_of",
    "ref_file_name",
    "ref_root",
    "reserved_segment",
]


#: The directories a branch writes its own files into under ``tree/<branch>/``. `lance_docs/lance/format/table/branch_tag.md` § "Branch
#: Dataset Layout" lists the first four; ``data`` holds the files a branch writes itself (measured on
#: pylance 12.0.0: an append to a branch lands its fragment under ``tree/<branch>/data/``). A
#: branch-scoped maintain credential grants exactly these and nothing else under the branch ([[LH-202]]).
BRANCH_FILE_DIRS: Final = ("_versions", "_transactions", "_deletions", "_indices", "data")

#: Segment names a branch may not carry: the directories above, plus the dataset-root names a branch
#: directory would shadow (``_refs``, ``tree`` itself, and a MemWAL directory, :func:`is_mem_wal_dir`). A segment equal
#: to one of them puts the branch's files where Lance looks for another ref's.
_RESERVED_SEGMENTS: Final = frozenset({*BRANCH_FILE_DIRS, "_refs", "tree"})

#: The MemWAL directory's name when its index carries no directory id.
_MEM_WAL_DIR: Final = "_mem_wal"

#: The directory a dataset root keeps its branches under.
BRANCH_CONTAINER: Final = "tree"


def ref_root(dataset_root: str, branch: str | None) -> str:
    """The directory a ref keeps its own files under: the dataset root for main, ``<root>/tree/<branch>`` for a branch.

    A handle checked out on a branch answers the dataset root as its ``uri`` (measured on pylance 13.0.0), so a reader of
    a branch's own files names the branch to find them.
    """
    root = dataset_root.rstrip("/")
    return f"{root}/{BRANCH_CONTAINER}/{branch}" if branch else root


def reserved_segment(name: str) -> str | None:
    """The first segment of ``name`` that is a layout name, or ``None``."""
    return next((segment for segment in name.split("/") if segment in _RESERVED_SEGMENTS or is_mem_wal_dir(segment)), None)


def is_mem_wal_dir(name: str) -> bool:
    """Whether a directory at a dataset root named ``name`` is a MemWAL's: ``_mem_wal``, or ``_<dir id>_mem_wal``, in any case.

    Lance's own rule (``is_mem_wal_dir_name``, ``rust/lance-table/src/system_index/mem_wal.rs`` at v15.0.0). pylance 15.0.0
    names a new MemWAL's directory by an id of eight hex digits (``_4f30264b_mem_wal/``, measured 2026-12-03), so no
    fixed name finds it.
    """
    lowered = name.lower()
    return lowered == _MEM_WAL_DIR or (lowered.startswith("_") and lowered.endswith(_MEM_WAL_DIR) and len(lowered) > len(_MEM_WAL_DIR) + 1)


def branches_inside(name: str, branches: Iterable[str]) -> list[str]:
    """The branches whose directory lies under ``tree/<name>/``, deepest first.

    Deepest first because that is the order a delete has to take them in: removing a parent before its
    child leaves the parent's files behind (Lance keeps a directory another branch lives in).
    """
    return sorted((b for b in branches if b.startswith(f"{name}/")), key=lambda b: (-b.count("/"), b))


def branches_enclosing(name: str, branches: Iterable[str]) -> list[str]:
    """The branches whose directory ``tree/<name>/`` lies under, shallowest first."""
    return sorted((b for b in branches if name.startswith(f"{b}/")), key=lambda b: (b.count("/"), b))


def lies_in_files_of(name: str, parent: str) -> bool:
    """Whether branch ``name``'s directory is one of ``parent``'s own file directories or inside one.

    ``a/_versions`` and ``a/data/x`` are; ``a/b`` is not. Deleting such a branch removes ``parent``'s files
    with it, because Lance removes the branch's directory recursively.
    """
    if not name.startswith(f"{parent}/"):
        return False
    return name[len(parent) + 1 :].split("/", 1)[0] in BRANCH_FILE_DIRS


def ref_file_name(name: str) -> str:
    """The file a branch or tag named ``name`` lives in, under ``_refs/branches`` or ``_refs/tags``: the name URL-encoded plus ``.json``.

    `lance_docs/lance/format/table/branch_tag.md` § "Branch Metadata Path" writes ``/`` as ``%2F``, and pylance
    percent-encodes every non-ASCII byte as well: measured on 13.0.0 over every character class the grammar admits
    (branch ``räksmörgås`` is ``r%C3%A4ksm%C3%B6rg%C3%A5s.json``, and a tag of 41 ``ä`` a 251-byte file), the file is
    `quote` with nothing kept safe.
    """
    return f"{quote(name, safe='')}.json"


def branch_named_by(location: str, branches: Iterable[str]) -> str | None:
    """The branch whose directory ``location`` is (``<root>/tree/<name>``), or ``None``.

    The longest match wins, so ``<root>/tree/a/b`` names ``a/b`` and not ``a``.
    """
    path = location.rstrip("/")
    named = [b for b in branches if path.endswith(f"/{BRANCH_CONTAINER}/{b}")]
    return max(named, key=len, default=None)
