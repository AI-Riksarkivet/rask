"""The repository names no institution: the lint refuses the name anywhere but inside an address (owner, 2026-12-14).

Driven on a tree of the test's own with no `.git`, as `dagger call lint` sees the source: the name in prose, a chart
value, a package name and an identifier is refused, in any case and in every spelling that would hide it from a plain
match; the same name inside a repository address, the Pages host and the image registry is not, and neither is a
vendored subchart or upstream's Lance docs. This file names the institution to plant it, so the lint leaves it out.
"""

from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from tests.script_module import script


_PLANTED: Final = frozendict(
    {
        "chart/Chart.yaml": "maintainers:\n  - name: Riksarkivet\n",
        "frontend/console/src/app.css": "@import '@riksarkivet/ui/styles.css';\n",
        "frontend/console/vite.config.ts": "import { riksarkivetUi } from 'x';\n",
        "docs/hyphen.md": "Built at Riks-arkivet.\n",
        "docs/cyrillic.md": "Rіksarkivet\n",
        "README.md": (
            "https://github.com/AI-Riksarkivet/rask and `gh issue list -R AI-Riksarkivet/rask`\n"
            "https://ai-riksarkivet.github.io/rask/ and ghcr.io/ai-riksarkivet/lance-rest-catalog\n"
            '"@ui-kit/core": "github:AI-Riksarkivet/ui#abc", "AI-Riksarkivet-ui-efac05b"\n'
            'REGISTRY = "ghcr.io/ai-riksarkivet"\n'
            "Copyright 2026 AI-Riksarkivet\n"
        ),
        "chart/charts/nats/values.yaml": "# Riksarkivet\n",
        "lance_docs/lance/index.md": "Riksarkivet\n",
    }
)


@pytest.fixture
def lint(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/the_repository_names_no_institution.py`."""
    return script("the_repository_names_no_institution", monkeypatch)


def test_the_lint_reports_each_place_a_file_names_an_institution_outside_an_address(
    lint: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, text in _PLANTED.items():
        planted = tmp_path / name
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_text(text, encoding="utf-8")

    assert lint.main(["--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "README.md:5: 'Riksarkivet'",
        "chart/Chart.yaml:2: 'Riksarkivet'",
        "docs/cyrillic.md:1: 'Riksarkivet'",
        "docs/hyphen.md:1: 'Riks-arkivet'",
        "frontend/console/src/app.css:1: 'riksarkivet'",
        "frontend/console/vite.config.ts:1: 'riksarkivet'",
    ]
