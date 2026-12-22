"""The code names no reference product: fail when a code file names a product rask's design research reads.

A comment gives rask's own reason. The comparison with another product belongs in `docs/`, which this does not judge.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from _files_under import files_under
from _judged_text import judged_text, line_hits, spelled


ROOT = Path(__file__).resolve().parent.parent

REFERENCE_PRODUCTS = frozenset({"gravitino", "lakekeeper", "polaris"})
CODE_TREES = ("packages", "services", "tests", "chart", "deploy", "scripts", "frontend", ".dagger", ".docker", ".github")
CODE_FILES = ("conftest.py", "Makefile", "pyproject.toml", "prek.toml", ".importlinter", ".vulture-whitelist.py")
#: Vendored charts, models generated from upstream's schemas, this lint and its test.
EXCLUDED = (
    "/charts/",
    "packages/lakehouse/src/lakehouse/events/openlineage_models.py",
    "scripts/code_names_no_reference_product.py",
    "tests/unit/test_the_code_names_no_reference_product.py",
)


def pattern(names: frozenset[str]) -> re.Pattern[str]:
    """One case-insensitive alternation over the names, each as `_judged_text.spelled`."""
    return re.compile("|".join(spelled(name) for name in sorted(names)), re.IGNORECASE)


def code_files(root: Path) -> list[str]:
    """The files to judge, relative to `root`."""
    return [name for name in files_under(root, [*CODE_TREES, *CODE_FILES]) if not any(excluded in name for excluded in EXCLUDED)]


def main(argv: Sequence[str] | None = None) -> int:
    """Print every place a code file names a reference product, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    found = pattern(REFERENCE_PRODUCTS)
    hits: list[str] = []
    for name in code_files(args.root):
        text = judged_text(args.root / name)
        if text is not None:
            hits += line_hits(name, text, found)
    for hit in hits:
        print(hit)
    if hits:
        print(
            f"{len(hits)} place(s) where code names a reference product; write the rationale itself and keep the comparison in docs/ or an ADR",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
