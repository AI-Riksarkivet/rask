"""The lint that keeps another catalog product's name out of the code finds it however it is spelled.

`docs/`, vendored files, installed packages and build output may hold the name. So may this file, which the lint skips. The
test's tree has no `.git`, as in CI.
"""

from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from tests.script_module import script


_PLANTED: Final = frozendict(
    {
        "services/catalog/src/catalog/doors.py": "LIMIT = 1000  # the ceiling Lakekeeper's batch check uses\n",
        "tests/unit/test_doors.py": "# LAKEKEEPER parity\n",
        "docs/research.md": "Lakekeeper's console keeps its notifications in the browser.\n",
        "deploy/fixtures/nats/chart/charts/nats/values.yaml": "# vendored upstream: lakekeeper\n",
        "frontend/console/node_modules/pkg/index.js": "// lakekeeper\n",
        "frontend/console/build/app.js": "// lakekeeper\n",
        # The surrogate is written as a single byte, so the file is not UTF-8.
        "scripts/latin1.sh": "# caf\udce9 lakekeeper\n",
        "deploy/hyphen.yaml": "# Lake-keeper\n",
        "chart/templates/build/cyrillic.yaml": "# l\u0430kekeeper\n",
        ".github/zero-width.yml": "# lake\u200bkeeper\n",
        ".dagger/wrapped.go": "// the Lake\n// keeper batch check\n",
    }
)


@pytest.fixture
def lint(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/code_names_no_reference_product.py`."""
    return script("code_names_no_reference_product", monkeypatch)


def test_the_lint_reports_each_place_code_names_a_reference_product(lint: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name, text in _PLANTED.items():
        planted = tmp_path / name
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_bytes(text.encode("utf-8", errors="surrogateescape"))

    assert lint.main(["--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        ".dagger/wrapped.go:1: 'Lake\\n// keeper'",
        ".github/zero-width.yml:1: 'lakekeeper'",
        "chart/templates/build/cyrillic.yaml:1: 'lakekeeper'",
        "deploy/hyphen.yaml:1: 'Lake-keeper'",
        "scripts/latin1.sh:1: 'lakekeeper'",
        "services/catalog/src/catalog/doors.py:1: 'Lakekeeper'",
        "tests/unit/test_doors.py:1: 'LAKEKEEPER'",
    ]
