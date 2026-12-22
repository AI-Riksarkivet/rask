"""With `--require-live`, a run of the live tests fails when any of them was skipped.

A live test skips itself when it lacks an address or a token, and pytest calls such a run a success.
"""

import subprocess
import sys
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
_E2E = _ROOT / "tests" / "e2e-py"


def _drive(tmp_path: Path, body: str, *flags: str) -> subprocess.CompletedProcess[str]:
    """Run pytest on a file that holds `body`, with the hooks of `tests/e2e-py/require_live.py`.

    The `conftest.py` of the live tests is not loaded, because it would look for a running lakehouse.
    """
    (tmp_path / "conftest.py").write_text(
        f"import sys\nsys.path.insert(0, {str(_E2E)!r})\nfrom require_live import pytest_addoption, pytest_sessionfinish\n",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(body, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(tmp_path / "test_probe.py"), *flags],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )


_SKIPS = """
import pytest


def test_it_runs() -> None:
    assert True


def test_it_skips() -> None:
    pytest.skip("no port-forward")
"""


def test_a_run_that_skipped_fails_under_require_live(tmp_path: Path) -> None:
    result = _drive(tmp_path, _SKIPS, "--require-live")

    assert result.returncode != 0, f"a live drive skipped a test and still reported success:\n{result.stdout}\n{result.stderr}"
    assert "skipped" in (result.stdout + result.stderr).lower(), "the failure does not say what was skipped, so an operator cannot act on it"


def test_a_clean_run_passes_under_the_flag(tmp_path: Path) -> None:
    result = _drive(tmp_path, "def test_it_runs() -> None:\n    assert True\n", "--require-live")

    assert result.returncode == 0, f"a fully-passing live drive was refused:\n{result.stdout}\n{result.stderr}"
