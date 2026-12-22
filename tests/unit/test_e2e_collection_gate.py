"""What a run of the live tests in `tests/e2e-py` selects.

The tests are only collected. A live test module that cannot be imported fails here too, long before its own CI job.
"""

import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = "tests/e2e-py"


def _collected(*args: str) -> list[str]:
    """The ids of the tests that pytest would run with `args`, in that order."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov", "-p", "no:cacheprovider", E2E_DIR, *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"collecting {E2E_DIR} {' '.join(args)} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    return [line for line in proc.stdout.splitlines() if line.startswith(f"{E2E_DIR}/")]


def test_a_plain_live_drive_selects_no_chaos_drill_no_soak_and_no_load():
    """Each of these needs a flag of its own.

    A chaos drill (`--chaos`) takes services down, and a load test (`--load`) uses up the cluster's capacity. The soak
    (`--soak`) reads what an earlier run left.
    """
    drills = set(_collected("-m", "chaos", "--chaos"))
    soak = set(_collected("-m", "soak", "--soak", "kept-drive.json"))
    load = set(_collected("-m", "load", "--load"))
    plain = set(_collected()) | set(_collected("-m", "phase1"))

    assert drills and soak and load, "no chaos drill, soak or load leg is selected even when the run asks for them, so this gate checks nothing"
    assert drills.isdisjoint(plain) and soak.isdisjoint(plain) and load.isdisjoint(plain)


def test_a_drive_that_asks_for_the_drills_runs_them_after_every_other_test():
    """A test that ran after a drill would meet services that have only just come back."""
    drills = set(_collected("-m", "chaos", "--chaos"))
    every = _collected("--chaos")
    acceptance = _collected("-m", "phase1", "--chaos")

    assert drills, "no chaos drill is selected even when the run asks for them, so this gate checks nothing"
    assert (set(every[-len(drills) :]), set(acceptance[-len(drills) :])) == (drills, drills)
