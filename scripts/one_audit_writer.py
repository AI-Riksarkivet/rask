"""The audit trail has one writer: fail when lakehouse code names the `lance.audit` logger outside it.

Every record on that logger reaches the trail, so one that `audit()` did not write would lack its vocabulary, format
version and request id. Ruff bans importing the logger (TID251 in `pyproject.toml`); this refuses its name written as a
string. A name put together at run time is not seen.
"""

import argparse
import ast
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from _files_under import files_under


ROOT = Path(__file__).resolve().parent.parent

WRITER = "packages/lakehouse/src/lakehouse/governed/audit.py"
#: The same name as `audit.AUDIT_LOGGER`.
LOGGER = "lance.audit"
LEAF = LOGGER.rpartition(".")[2]
SOURCE_TREES = ("packages/lakehouse/src", "services/catalog/src", "services/maintenance/src")


def names_the_logger(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Each line of `tree` that names the logger as a string, and what it wrote."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and (node.value == LOGGER or node.value.startswith(f"{LOGGER}.")):
            yield node.lineno, repr(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "getChild"
            and any(isinstance(arg, ast.Constant) and arg.value == LEAF for arg in [*node.args, *(keyword.value for keyword in node.keywords)])
        ):
            yield node.lineno, f"getChild({LEAF!r})"


def main(argv: Sequence[str] | None = None) -> int:
    """Print each place another module names the logger, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    hits = [
        f"{name}:{line}: {what}"
        for name in files_under(args.root, SOURCE_TREES)
        if name.endswith(".py") and name != WRITER
        for line, what in names_the_logger(ast.parse((args.root / name).read_text(encoding="utf-8"), filename=name))
    ]
    if hits:
        print(f"!! only {WRITER} names the `{LOGGER}` logger; these modules name it too:", *hits, sep="\n  ", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
