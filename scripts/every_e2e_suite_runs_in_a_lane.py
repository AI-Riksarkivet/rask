"""Every e2e suite runs in a CI lane or says why none runs it: fail on a marker no lane selects and no reason excuses.

A suite whose marker every lane leaves out passes on every push and runs nowhere (docs/agents/lessons.md, "An unrun lane
rots silently"). The lanes are the pytest calls over `tests/e2e-py` that `.github/workflows/ci.yml` reaches: those in
`scripts/e2e_stack.sh` while a step runs `make e2e-ci`, and those in the body of a `.dagger/*.go` function a step calls.
Each is collected as it runs, through pytest
itself with its own `-m` expression and flags, so the conftest's deselection of `chaos`, `soak` and `load` without
their flag applies as it does in the lane; this module is the plugin that records each selected test's markers. A
registered marker no lane selects passes only when its description in `pyproject.toml` says `runs in no CI lane:` and
why. Every `E2E_SUITES` entry in the Makefile must name a registered marker, and every registered marker must be
carried by a test. Run by `make lint` and `dagger call lint`.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from every_ci_lane_has_a_make_target import WORKFLOW, ci_functions


ROOT = Path(__file__).resolve().parent.parent

SUITE_DIR = "tests/e2e-py"
STACK_SCRIPT = Path("scripts/e2e_stack.sh")
DAGGER_DIR = Path(".dagger")
#: The phrase a marker's description carries when no lane runs it, followed by the reason.
NO_LANE = "runs in no CI lane:"
#: Where the plugin half of this module writes the markers of the tests a collection selected.
OUT_ENV = "RASK_LANE_MARKERS_OUT"

#: A pytest call over the suite in the stack script: what follows the suite's directory on a line that is no comment.
STACK_CALL = re.compile(rf"^(?!\s*#).*?{re.escape(SUITE_DIR)}\s+(.*)$", re.MULTILINE)
#: A bash array assignment, `NAME=(a b)`, which a call may expand as `"${NAME[@]}"`.
ARRAY = re.compile(r"^\s*([A-Z_]+)=\(([^)]*)\)", re.MULTILINE)
EXPANDED_ARRAY = re.compile(r"^\$\{([A-Z_]+)\[@\]\}$")
#: A pytest argv in a Dagger lane: `"-m", "<expression>"`, and on the same line any opt-in flag.
DAGGER_SELECTION = re.compile(r'"-m",\s*"([^"]+)"')
DAGGER_FLAG = re.compile(r'"(--chaos|--load)"')
#: Where a function of the Dagger module begins; an exported one is called by its name in kebab case.
DAGGER_FUNCTION = re.compile(r"^func (?:\([^)]*\) )?(\w+)\(")
#: How a CI step runs the stack script.
STACK_TARGET = re.compile(r"\bmake\s+e2e-ci\b")
#: Where a shell command's arguments end.
END_OF_ARGS = frozenset({"||", "&&", ";", "then", "\\", "|"})


def pytest_collection_finish(session: pytest.Session) -> None:
    """Write the markers of each test the collection kept to the file `OUT_ENV` names."""
    out = os.environ.get(OUT_ENV)
    if out:
        Path(out).write_text(json.dumps([sorted({mark.name for mark in item.iter_markers()}) for item in session.items]), encoding="utf-8")


def stack_lanes(script: str, scratch: Path) -> list[list[str]]:
    """The arguments of each pytest call over the suite in the stack script, its arrays expanded and its variables a
    path under `scratch` (a drive kept or soaked: collection reads neither)."""
    arrays = {name: shlex.split(body) for name, body in reversed(ARRAY.findall(script))}
    lanes: list[list[str]] = []
    for found in STACK_CALL.finditer(script):
        argv: list[str] = []
        for token in shlex.split(found[1].removesuffix("\\"), comments=True):
            if token in END_OF_ARGS:
                break
            if expanded := EXPANDED_ARRAY.match(token):
                argv += arrays.get(expanded[1], [])
            elif "$" in token:
                argv.append(str(scratch / f"lane-{len(lanes)}-{len(argv)}"))
            else:
                argv.append(token)
        lanes.append(argv)
    return lanes


def runs_the_stack(workflow: str) -> bool:
    """Whether a step of the workflow runs the stack script."""
    return any(STACK_TARGET.search(step.get("run", "")) for job in yaml.safe_load(workflow)["jobs"].values() for step in job.get("steps", []))


def dagger_lanes(sources: Sequence[str], called: set[str]) -> list[list[str]]:
    """The `-m` expression of each pytest call in the body of a Dagger function CI calls, with the opt-in flags its line
    passes."""
    lanes: list[list[str]] = []
    for source in sources:
        function = ""
        for line in source.splitlines():
            if begun := DAGGER_FUNCTION.match(line):
                function = re.sub(r"(?<!^)(?=[A-Z])", "-", begun[1]).lower()
            if function not in called or '"python", "-m"' in line:
                continue
            lanes += [["-m", found[1], *DAGGER_FLAG.findall(line)] for found in DAGGER_SELECTION.finditer(line)]
    return lanes


def selected_markers(root: Path, argv: Sequence[str], out: Path) -> list[set[str]]:
    """The markers of each test a collection of the suite under `argv` keeps, collected by pytest in a process of its own
    that writes them to `out`."""
    collected = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-p", Path(__file__).stem, SUITE_DIR, *argv],
        cwd=root,
        env={**os.environ, OUT_ENV: str(out), "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).parent), os.environ.get("PYTHONPATH")]))},
        capture_output=True,
        text=True,
        check=False,
    )
    if collected.returncode not in (0, 5) or not out.exists():
        raise RuntimeError(f"collecting {SUITE_DIR} {shlex.join(argv)} failed ({collected.returncode}):\n{collected.stdout}{collected.stderr}")
    return [set(markers) for markers in json.loads(out.read_text(encoding="utf-8"))]


def registered_markers(pyproject: str) -> dict[str, str]:
    """Each marker the pytest configuration registers, with its description."""
    lines = tomllib.loads(pyproject)["tool"]["pytest"]["ini_options"]["markers"]
    return {name.strip(): description.strip() for name, _, description in (line.partition(":") for line in lines)}


def make_suites(makefile: str) -> list[str]:
    """The suites `E2E_SUITES` lists, each spelled as its marker."""
    found = re.search(r"^E2E_SUITES\s*=\s*(.*)$", makefile, re.MULTILINE)
    return [suite.replace("-", "_") for suite in found[1].split()] if found else []


def findings(root: Path) -> list[str]:
    """What the lanes, the markers and `E2E_SUITES` leave unrun or unexplained, one line each."""
    markers = registered_markers((root / "pyproject.toml").read_text(encoding="utf-8"))
    sources = [path.read_text(encoding="utf-8") for path in sorted((root / DAGGER_DIR).glob("*.go"))]
    workflow = (root / WORKFLOW).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as held:
        scratch = Path(held)
        stack = stack_lanes((root / STACK_SCRIPT).read_text(encoding="utf-8"), scratch) if runs_the_stack(workflow) else []
        lanes = [*stack, *dagger_lanes(sources, ci_functions(workflow))]
        if not lanes:
            return [f"{WORKFLOW} reaches no pytest call over {SUITE_DIR} in {STACK_SCRIPT} or {DAGGER_DIR}/*.go"]
        collections = [["--chaos", "--load", "--soak", str(scratch / "every")], *lanes]
        with ThreadPoolExecutor() as pool:
            everything, *per_lane = pool.map(lambda argv, n: selected_markers(root, argv, scratch / f"markers-{n}.json"), collections, range(len(collections)))
    run: set[str] = set()
    for lane_tests in per_lane:
        for carried_by_test in lane_tests:
            run |= carried_by_test
    carried: set[str] = set()
    for carried_by_test in everything:
        carried |= carried_by_test
    problems = [f"{name} is registered and no test in {SUITE_DIR} carries it" for name in markers if name not in carried]
    problems += [
        f"no lane runs a test marked {name}: run it in a lane, or say `{NO_LANE} <why>` in its pyproject.toml description"
        for name, description in markers.items()
        if name in carried and name not in run and NO_LANE not in description
    ]
    suites = make_suites((root / "Makefile").read_text(encoding="utf-8"))
    problems += [f"E2E_SUITES lists {suite}, which no marker registers" for suite in suites if suite not in markers]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """Print every e2e suite that runs nowhere unexplained, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    problems = findings(args.root)
    for problem in problems:
        print(f"!! {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"e2e: every suite in {SUITE_DIR} runs in a lane or says why none runs it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
