"""The repository names no institution: fail when a file names one outside an address.

rask belongs to no institution. The name may stand only where an address needs it: a GitHub repository, its Pages site
and the image registry.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from _files_under import files_under
from _judged_text import judged_text, spelled


ROOT = Path(__file__).resolve().parent.parent

INSTITUTIONS = frozenset({"riksarkivet"})
#: What stands before the name in an address.
ADDRESS_OWNER = "ai-"
#: An address whatever follows the name.
REGISTRY = "ghcr.io/ai-"
#: What follows the name in any other address: a path, the Pages host, or `<repo>-<sha>` as bun's lockfile writes it.
ADDRESS_TAIL = re.compile(r"/|\.github\.io|-[a-z0-9_.-]+-[0-9a-f]{7}\b", re.IGNORECASE)
#: Vendored files, this script, and its test.
EXCLUDED = (
    "/charts/",
    "lance_docs/",
    "scripts/the_repository_names_no_institution.py",
    "tests/unit/test_the_repository_names_no_institution.py",
)


def mentions(text: str, found: re.Pattern[str]) -> list[tuple[int, str]]:
    """The line and text of each match that is not inside an address."""
    hits: list[tuple[int, str]] = []
    for match in found.finditer(text):
        before = text[max(match.start() - len(REGISTRY), 0) : match.start()].lower()
        if before == REGISTRY or (before.endswith(ADDRESS_OWNER) and ADDRESS_TAIL.match(text, match.end())):
            continue
        hits.append((text.count("\n", 0, match.start()) + 1, match.group(0)))
    return hits


def main(argv: Sequence[str] | None = None) -> int:
    """Print every place a file names an institution outside an address, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    found = re.compile("|".join(spelled(name) for name in sorted(INSTITUTIONS)), re.IGNORECASE)
    hits: list[str] = []
    for name in files_under(args.root, ["."]):
        if any(excluded in f"/{name}" or name.startswith(excluded) for excluded in EXCLUDED):
            continue
        path = args.root / name
        text = judged_text(path) if path.is_file() else None
        if text is not None:
            hits += [f"{name}:{line}: {match!r}" for line, match in mentions(text, found)]
    for hit in hits:
        print(hit)
    if hits:
        print(f"{len(hits)} place(s) where a file names an institution outside an address; describe rask by what it is", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
