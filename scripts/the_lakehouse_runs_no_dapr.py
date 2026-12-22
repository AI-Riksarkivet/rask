"""The lakehouse runs no Dapr (ADR 0207): fail when a code file names it.

Ruff and import-linter keep it out of the packages. This covers the rest: the charts, the Dagger lanes, the scripts and
the Makefile. `docs/` is not judged.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from _files_under import files_under
from _judged_text import judged_text, line_hits, spelled


ROOT = Path(__file__).resolve().parent.parent

NAME = re.compile(spelled("dapr"), re.IGNORECASE)
#: Allowed anywhere, since the Makefile and the Dagger lane run this script by it.
OWN_NAME = "the_lakehouse_runs_no_dapr"
CODE_TREES = ("packages", "services", "tests", "chart", "deploy", "scripts", "frontend", ".dagger", ".docker", ".github")
CODE_FILES = ("conftest.py", "Makefile", "pyproject.toml", "prek.toml", ".importlinter", ".vulture-whitelist.py")
#: The files that name it in order to refuse it.
GUARDS = frozenset(
    {
        "pyproject.toml",
        ".importlinter",
        "scripts/the_lakehouse_runs_no_dapr.py",
        "tests/unit/test_the_lakehouse_runs_no_dapr.py",
    }
)
VENDORED = ("/charts/",)


def code_files(root: Path) -> list[str]:
    """The code files to judge, without the vendored ones and `GUARDS`."""
    return [name for name in files_under(root, [*CODE_TREES, *CODE_FILES]) if name not in GUARDS and not any(part in name for part in VENDORED)]


def main(argv: Sequence[str] | None = None) -> int:
    """Print every place a code file names Dapr, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    hits: list[str] = []
    for name in code_files(args.root):
        text = judged_text(args.root / name)
        if text is not None:
            hits += line_hits(name, text.replace(OWN_NAME, ""), NAME)
    for hit in hits:
        print(hit)
    if hits:
        print(
            f"{len(hits)} place(s) where code names Dapr: the lakehouse runs none (ADR 0207, the rask-dapr skill names where each need is met)",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
