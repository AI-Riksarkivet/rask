"""Fail the lakehouse image's build when OpenBLAS or pyarrow would run more than `WIDTH` threads.

Both size their pool to the CPUs of the node, whatever the pod's quota, unless `OMP_NUM_THREADS` is set. On a builder with
one CPU, only a missing or malformed variable is caught.
"""

import importlib
import os
import sys


#: Threads each pool may run. A wider pool would compete with Lance's threads for the pod's CPU.
WIDTH = 1


def main() -> int:
    """Exit 0 when `OMP_NUM_THREADS` declares a thread count and no pool runs more than `WIDTH` threads, else 1."""
    declared = os.environ.get("OMP_NUM_THREADS", "")
    if not declared.isdecimal() or int(declared) < 1:
        print(f"pool gate FAILED — the image declares no positive thread count in OMP_NUM_THREADS (read {declared!r})", file=sys.stderr)
        return 1
    widths = measure()
    report = ", ".join(f"{pool} {width}" for pool, width in widths.items())
    if any(width > WIDTH for width in widths.values()):
        print(f"pool gate FAILED — a pool runs more than {WIDTH} thread under OMP_NUM_THREADS={declared}: {report}", file=sys.stderr)
        return 1
    print(f"pool gate: {report} (OMP_NUM_THREADS={declared})")
    return 0


def measure() -> dict[str, int]:
    """Return how many threads each pool runs. OpenBLAS also computes on the thread that calls it, so that one is counted."""
    before = _thread_count()
    # Imported here, because OpenBLAS starts its threads when numpy loads it.
    importlib.import_module("numpy")
    openblas_workers = _thread_count() - before
    import pyarrow

    return {"OpenBLAS": 1 + openblas_workers, "pyarrow CPU pool": pyarrow.cpu_count()}


def _thread_count() -> int:
    return len(os.listdir("/proc/self/task"))


if __name__ == "__main__":
    raise SystemExit(main())
