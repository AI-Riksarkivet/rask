"""The lakehouse names no client: fail when a file the lakehouse owns names one.

A client's integration values live in the client's own repository, so deleting a client changes no file here (CLAUDE.md).
The clients are the workspace members and fixtures outside the lakehouse, and those in `DEPARTED`. Repository tooling and
`docs` are not judged.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from _files_under import files_under
from _judged_text import judged_text, line_hits, spelled


ROOT = Path(__file__).resolve().parent.parent

LAKEHOUSE_MEMBERS = (
    "services/catalog",
    "services/maintenance",
    "packages/lakehouse",
)
#: Development stand-ins for what the platform runs. A fixture missing here counts as a client.
PLATFORM_FIXTURES = ("dex", "external-secrets", "nats", "observability", "openbao", "postgres", "registry", "rustfs")
LAKEHOUSE_CONSOLE = ("frontend", ".docker/frontend.dockerfile")
#: `lakehouse_files` adds the overlays, `deploy/values-*.yaml`.
LAKEHOUSE_DEPLOY = ("chart", "deploy/alerting", "deploy/k3s", "deploy/kind", ".docker/rest-catalog.dockerfile")
LAKEHOUSE_TESTS = ("tests/unit", "tests/chart", "tests/integration", "tests/e2e-py", "conftest.py", "pyproject.toml")
VENDORED = ("/charts/",)
#: Tests that name a client to show it refused.
CLIENT_GATES = ("tests/chart/test_the_product_chart_renders_no_client.py", "tests/unit/test_the_no_client_lint_sees_a_departed_client.py")

#: Clients with no directory here to read a name from. A client joins this list in the commit that deletes it.
DEPARTED = frozenset({
    "annotator", "asr", "assist", "client-kit", "compute", "diarize", "dummy", "explorer", "flows", "htr", "insid3", "kg",
    "kuberay-operator", "mailpit", "notifications", "nvidia-device-plugin", "ray-cluster", "ray-cluster-env", "ray-kit",
    "search", "studio", "table-maintenance", "topics", "viewer", "voiceprint",
})  # fmt: skip
#: Matched only as a path under `microfrontends/`, since the lakehouse uses both words itself.
CONSOLE_ZONES = frozenset({"home", "lakehouse"})

#: Names that are also ordinary words (`re.search`, OpenFGA's `viewer`), matched only where one is used as a name.
AMBIGUOUS = frozenset({"assist", "compute", "dummy", "explorer", "flows", "kg", "notifications", "search", "topics", "viewer"})


def client_names(root: Path) -> set[str]:
    """Every client this repository hosts."""
    members = {f"{kind}/{d.name}" for kind in ("services", "packages") for d in (root / kind).iterdir() if (d / "pyproject.toml").is_file()}
    names = {m.split("/", 1)[1] for m in members - set(LAKEHOUSE_MEMBERS)}
    names |= {d.name for d in (root / "deploy/fixtures").iterdir() if (d / "fixture.env").is_file()} - set(PLATFORM_FIXTURES)
    return names


def pattern(names: set[str]) -> re.Pattern[str]:
    """A pattern that finds any of `names`: a whole word, or for an ambiguous one only where it is used as a name."""

    path = r"(?:services|packages|frontend|fixtures|runners|microfrontends)/"
    plain = [spelled(n) for n in names - AMBIGUOUS - CONSOLE_ZONES]
    role = r"(?:service|release|fixture|zone|client|runner|plane|inbox|image|account)"
    # In order: a path, an account or object, an import, a backticked name, a possessive, a dotted module, a module file, a
    # path inside its tree, an image and tag, a versioned name, "<name> service".
    forms = (
        r"{path}{s}\b", r"\b(?:sa|rask(?:-[a-z0-9]+)*)-{s}\b", r"\bservices\.{s}\b", r"`{s}`", r"\b{s}'s\b",
        r"\b{s}\.[a-z_]+\.[a-z_]", r"\b{s}\.py\b", r"\b{s}/\w+(?:/|\.py\b)", r"\b{s}:\w[\w.-]*", r"\b{s}-\d", r"\b{s} {role}\b",
    )  # fmt: skip
    named = [form.format(path=path, s=spelled(n), role=role) for n in names & AMBIGUOUS for form in forms]
    named += [rf"\bmicrofrontends/{spelled(n)}\b" for n in names & CONSOLE_ZONES]
    parts = [*named, *([rf"\b(?:{'|'.join(sorted(plain))})\b"] if plain else [])]
    return re.compile("|".join(parts) if parts else r"(?!)", re.IGNORECASE)


def lakehouse_files(root: Path) -> list[str]:
    """The lakehouse's files, relative to `root`, without the vendored ones and `CLIENT_GATES`."""
    overlays = sorted(str(p.relative_to(root)) for p in (root / "deploy").glob("values-*.yaml"))
    scope = [*LAKEHOUSE_MEMBERS, *LAKEHOUSE_CONSOLE, *LAKEHOUSE_DEPLOY, *overlays, *LAKEHOUSE_TESTS, *(f"deploy/fixtures/{f}" for f in PLATFORM_FIXTURES)]
    return [f for f in files_under(root, scope) if not any(v in f for v in VENDORED) and f not in CLIENT_GATES]


def main(argv: Sequence[str] | None = None) -> int:
    """Print every place a lakehouse file names a client, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    found = pattern(client_names(args.root) | DEPARTED | CONSOLE_ZONES)
    hits: list[str] = []
    for name in lakehouse_files(args.root):
        text = judged_text(args.root / name)
        if text is not None:
            hits += line_hits(name, text, found)
    for hit in hits:
        print(hit)
    if hits:
        print(f"{len(hits)} place(s) where a lakehouse file names a client; the lakehouse names no client (CLAUDE.md)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
