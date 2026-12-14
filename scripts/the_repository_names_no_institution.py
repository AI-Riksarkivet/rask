"""The repository names no institution: fail when any file names one other than inside an address it owns.

Owner, 2026-12-14: rask is an agnostic lakehouse that belongs to no institution, so no file describes it by one, and the
name is forbidden anywhere in the repository. The one place it may stand is an address the code cannot change by itself:
a repository on GitHub (`AI-Riksarkivet/<repo>`, in a URL, a `github:` dependency or a `gh` command), its Pages site
(`ai-riksarkivet.github.io`) and the image registry (`ghcr.io/ai-riksarkivet/`). Those change in one sweep when the
repository moves. A rule about what files say is a lint, so this runs in `make lint` and `dagger call lint`.

`INSTITUTIONS` is the one place in the repository that names one outside an address.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from _files_under import files_under
from _judged_text import judged_text, spelled


ROOT = Path(__file__).resolve().parent.parent

#: The names no file may carry outside an address, matched in any case.
INSTITUTIONS = frozenset({"riksarkivet"})
#: The owner prefix an address spells the name with; the registry, which is an address whatever follows it; and what
#: follows the name in any other address: a repository path, the Pages host, or the `<owner>-<repo>-<sha>` tag bun's
#: lockfile files a GitHub dependency under.
ADDRESS_OWNER = "ai-"
REGISTRY = "ghcr.io/ai-"
ADDRESS_TAIL = re.compile(r"/|\.github\.io|-[a-z0-9_.-]+-[0-9a-f]{7}\b", re.IGNORECASE)
#: Vendored upstream files rask does not write (the chart's packaged subcharts, upstream's Lance docs), this lint, and its
#: own test, which plants the name to show it refused.
EXCLUDED = (
    "/charts/",
    "lance_docs/",
    "scripts/the_repository_names_no_institution.py",
    "tests/unit/test_the_repository_names_no_institution.py",
)


def mentions(text: str, found: re.Pattern[str]) -> list[tuple[int, str]]:
    """Each match of ``found`` in ``text`` that is not inside an address, as its line and the match."""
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
