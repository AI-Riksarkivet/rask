"""Fail an image build when a module of its packages cannot be imported from the image's venv.

The tests cannot see a dependency a package forgot to declare: they run in the workspace venv, where another package may
bring it.

    import-gate.py <package> [<package> ...] [--absent <module> ...]

A module after `--absent` fails the build when the venv can import it.

Dagger does not print the output of a failed build step. To read the report, make the image's venv on the host, with every
`--package` its dockerfile names:

    UV_PROJECT_ENVIRONMENT=/tmp/gatevenv uv sync --frozen --no-dev --package <package>
    /tmp/gatevenv/bin/python .docker/import-gate.py <package>
"""

import importlib
import importlib.util
import pkgutil
import sys


def main(argv: list[str]) -> int:
    packages, absent = _split(argv)
    if not packages:
        print("import-gate: no packages given", file=sys.stderr)
        return 2

    failures: list[str] = []
    executed: list[str] = []

    modules: list[str] = []
    for package in packages:
        # Any error fails here, unlike for a submodule below: the submodules are found through the package, so none of them
        # was checked.
        try:
            found = importlib.import_module(package)
        except Exception as exc:  # noqa: BLE001 — a per-module verdict: whatever the import raised is reported
            kind = "" if _is_packaging_failure(exc) else " (raised on import, so none of its modules was imported)"
            failures.append(f"{package}: {type(exc).__name__}: {exc}{kind}")
            continue
        modules.append(package)
        modules += [m.name for m in pkgutil.walk_packages(found.__path__, package + ".")]

    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 — a per-module verdict: whatever the import raised is classified and reported
            line = f"{name}: {type(exc).__name__}: {exc}"
            (failures if _is_packaging_failure(exc) else executed).append(line)

    # Not a failure: `catalog.main` builds its settings when imported, which needs an environment the build does not have.
    for line in executed:
        print(f"import gate: NOT a packaging problem, module executed and raised — {line}")

    present = [name for name in absent if importlib.util.find_spec(name) is not None]

    attempted = len(modules) + len(failures) + len(executed)
    if failures:
        print(f"import gate FAILED — {len(failures)}/{attempted} modules could not be IMPORTED:")
        for line in failures:
            print(f"  {line}")
    if present:
        print(f"import gate FAILED — the image ships what it must not: {', '.join(present)}")
    if failures or present:
        return 1

    print(f"import gate: {len(modules)} modules OK ({', '.join(packages)})" + (f"; absent: {', '.join(absent)}" if absent else ""))
    return 0


def _split(argv: list[str]) -> tuple[list[str], list[str]]:
    """The packages to import, and the modules after `--absent` the image must not be able to import."""
    if "--absent" not in argv:
        return argv, []
    at = argv.index("--absent")
    return argv[:at], argv[at + 1 :]


def _is_packaging_failure(exc: BaseException) -> bool:
    """Whether an ImportError caused the failure, directly or behind an error a library raised in its place."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ImportError):
            return True
        current = current.__cause__ or current.__context__
    return False


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
