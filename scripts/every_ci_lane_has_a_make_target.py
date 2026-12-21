"""Every Dagger function CI calls has a make target that calls it: fail on a `dagger call` in ci.yml no target runs.

Rows land on `main` and its gates run locally first, so a CI lane with no local way to run it goes red unnoticed
(docs/agents/lessons.md, "A CI gate no local gate mirrors goes red unnoticed": `dagger call charts` failed on every push
for days while no `make` target ran it). Each `dagger call <function>` a step of `.github/workflows/ci.yml` runs, with a
job's matrix expanded, must be called by some recipe in the Makefile. Run by `make lint` and `dagger call lint`.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parent.parent

WORKFLOW = Path(".github/workflows/ci.yml")
MAKEFILE = Path("Makefile")
#: A function a step calls, literal or a matrix variable (`${{ matrix.gate }}`).
STEP_CALL = re.compile(r"\bdagger\s+call\s+(?:\$\{\{\s*matrix\.(?P<var>[\w-]+)\s*\}\}|(?P<name>[a-z][a-z0-9-]*))")
#: A function a recipe calls, through the Makefile's `$(DAGGER)` or the bare CLI.
RECIPE_CALL = re.compile(r"^\t.*(?:\$\(DAGGER\)|\bdagger)\s+call\s+([a-z][a-z0-9-]*)", re.MULTILINE)


def step_functions(run: str, matrix: dict[str, object]) -> set[str]:
    """The functions one step's `run` calls, a matrix variable read as each value its job's matrix lists."""
    called: set[str] = set()
    for found in STEP_CALL.finditer(run):
        if found["name"]:
            called.add(found["name"])
            continue
        values = matrix.get(found["var"])
        if not isinstance(values, list) or not values:
            raise ValueError(f"a step calls matrix.{found['var']}, which its job's matrix does not list")
        called.update(str(value) for value in values)
    return called


def ci_functions(workflow: str) -> set[str]:
    """Every function a step of the workflow calls."""
    called: set[str] = set()
    for job in yaml.safe_load(workflow)["jobs"].values():
        matrix = (job.get("strategy") or {}).get("matrix") or {}
        for step in job.get("steps", []):
            called |= step_functions(step.get("run", ""), matrix)
    return called


def make_functions(makefile: str) -> set[str]:
    """Every function some recipe of the Makefile calls."""
    return set(RECIPE_CALL.findall(makefile))


def main(argv: Sequence[str] | None = None) -> int:
    """Print every function CI calls that no make target calls, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    called = ci_functions((args.root / WORKFLOW).read_text(encoding="utf-8"))
    if not called:
        print(f"!! {WORKFLOW} calls no Dagger function: is {args.root} the repository?", file=sys.stderr)
        return 1
    missing = sorted(called - make_functions((args.root / MAKEFILE).read_text(encoding="utf-8")))
    for name in missing:
        print(f"!! {WORKFLOW} runs `dagger call {name}` and no {MAKEFILE} target calls it", file=sys.stderr)
    if missing:
        return 1
    print(f"ci: each of the {len(called)} Dagger functions {WORKFLOW} calls has a make target")
    return 0


if __name__ == "__main__":
    sys.exit(main())
