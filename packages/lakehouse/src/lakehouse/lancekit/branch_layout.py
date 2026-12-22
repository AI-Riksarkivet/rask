"""Where a branch's files are, and which branch names would put them among another branch's files.

Lance keeps branch `a/b` in `tree/a/b/`, inside the directory of branch `a`, and takes everything below a branch's
directories for that branch's own (`lance_docs/lance/format/table/branch_tag.md`). On pylance 12.0.0:

* a cleanup of `a` deletes old versions of a branch named `a/_versions`;
* deleting `a/_versions` deletes the whole history of `a`;
* deleting `a` while `a/b` exists removes only the ref, and leaves the files of `a` behind.
"""

from collections.abc import Iterable
from typing import Final
from urllib.parse import quote


__all__ = [
    "BRANCH_CONTAINER",
    "BRANCH_FILE_DIRS",
    "HIDDEN_BRANCH_TAG_PREFIX",
    "branch_named_by",
    "branches_enclosing",
    "branches_inside",
    "hides_a_branch",
    "is_mem_wal_dir",
    "lies_in_files_of",
    "ref_file_name",
    "ref_root",
    "reserved_segment",
]


#: The directories a branch writes its own files into, under `tree/<branch>/`. A credential for the maintenance of one
#: branch covers these and nothing else under the branch.
BRANCH_FILE_DIRS: Final = ("_versions", "_transactions", "_deletions", "_indices", "data")

#: Names that no segment of a branch name may have, since Lance looks there for another ref's files. The directories of
#: a MemWAL are refused too (`is_mem_wal_dir`).
_RESERVED_SEGMENTS: Final = frozenset({*BRANCH_FILE_DIRS, "_refs", "tree"})

#: The name of a MemWAL's directory when its index has no directory id.
_MEM_WAL_DIR: Final = "_mem_wal"

#: The directory under a dataset's root that holds its branches.
BRANCH_CONTAINER: Final = "tree"


#: The prefix of the tags that keep the versions that hidden branches start from (ADR 0229). A caller cannot write or
#: delete one. A branch delete that can be undone writes the tag before it removes the branch's reference file, and the
#: tag stays until the branch is listed again or its files are gone.
HIDDEN_BRANCH_TAG_PREFIX: Final = "rask.trash."


def hides_a_branch(tags: Iterable[str]) -> bool:
    """Whether a table with these tags has a branch that `branches.list()` does not return but that can be restored."""
    return any(tag.startswith(HIDDEN_BRANCH_TAG_PREFIX) for tag in tags)


def ref_root(dataset_root: str, branch: str | None) -> str:
    """The directory of a branch's own files, or the dataset's root for main.

    The `uri` of a dataset checked out on a branch is the dataset's root (pylance 13.0.0), so it does not tell.
    """
    root = dataset_root.rstrip("/")
    return f"{root}/{BRANCH_CONTAINER}/{branch}" if branch else root


def reserved_segment(name: str) -> str | None:
    """The first segment of a branch name that a branch may not have, if any."""
    return next((segment for segment in name.split("/") if segment in _RESERVED_SEGMENTS or is_mem_wal_dir(segment)), None)


def is_mem_wal_dir(name: str) -> bool:
    """Whether this is the name of a MemWAL's directory: `_mem_wal` or `_<directory id>_mem_wal`, in any case.

    The rule is Lance's own (`is_mem_wal_dir_name` in `system_index/mem_wal.rs`, v15.0.0).
    """
    lowered = name.lower()
    return lowered == _MEM_WAL_DIR or (lowered.startswith("_") and lowered.endswith(_MEM_WAL_DIR) and len(lowered) > len(_MEM_WAL_DIR) + 1)


def branches_inside(name: str, branches: Iterable[str]) -> list[str]:
    """The branches whose directory is inside this branch's, deepest first.

    Delete them in this order. Lance leaves a branch's files behind while another branch is inside its directory.
    """
    return sorted((b for b in branches if b.startswith(f"{name}/")), key=lambda b: (-b.count("/"), b))


def branches_enclosing(name: str, branches: Iterable[str]) -> list[str]:
    """The branches whose directory contains this branch's, shallowest first."""
    return sorted((b for b in branches if name.startswith(f"{b}/")), key=lambda b: (b.count("/"), b))


def lies_in_files_of(name: str, parent: str) -> bool:
    """Whether a branch's directory is among another's own files, as `a/_versions` and `a/data/x` are for `a`.

    Deleting such a branch deletes files of `parent`, because Lance deletes the branch's directory recursively.
    """
    if not name.startswith(f"{parent}/"):
        return False
    return name[len(parent) + 1 :].split("/", 1)[0] in BRANCH_FILE_DIRS


def ref_file_name(name: str) -> str:
    """The name of a branch's file under `_refs/branches`, or a tag's under `_refs/tags`.

    pylance percent-encodes every character but the unreserved ones, `/` and non-ASCII letters included (13.0.0).
    """
    return f"{quote(name, safe='')}.json"


def branch_named_by(location: str, branches: Iterable[str]) -> str | None:
    """The branch whose directory is at this location, or `None`. Where several names fit, it is the longest."""
    path = location.rstrip("/")
    named = [b for b in branches if path.endswith(f"/{BRANCH_CONTAINER}/{b}")]
    return max(named, key=len, default=None)
