"""The root `conftest.py` removes the OTLP variables of the environment before pytest imports any test module.

Dagger sets them for itself. An app built while a module is imported would send its telemetry there and hang the run on
retries. A fixture is too late, because fixtures run after the imports.
"""

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]

#: Reads the variable while it is imported. Read inside the test, it would be gone even if a fixture removed it.
_PROBE = """
import os
SEEN_AT_IMPORT = os.environ.get({var!r})


def test_the_variable_was_already_gone_when_this_module_was_imported():
    assert SEEN_AT_IMPORT is None, (
        "{var} was still set at COLLECTION time: the root conftest strips it too late, so a "
        "module-scope exporter has already been wired live. See conftest.py."
    )
"""


@pytest.fixture
def probe_dir() -> Iterator[Path]:
    """A directory inside the repository, since pytest loads the root `conftest.py` only for files beneath it.

    Its name starts with a dot, which keeps it out of every other run.
    """
    path = REPO_ROOT / f".otlp-probe-{os.getpid()}"
    path.mkdir(exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.mark.parametrize("var", ["OTEL_EXPORTER_OTLP_ENDPOINT"])
def test_the_harness_variable_is_gone_before_a_collected_module_is_imported(var: str, probe_dir: Path) -> None:
    probe = probe_dir / "test_otlp_probe.py"
    probe.write_text(_PROBE.format(var=var), encoding="utf-8")

    result = subprocess.run(
        # `-c` names this repository's configuration, so its root `conftest.py` is loaded.
        [sys.executable, "-m", "pytest", "-q", "--no-cov", "-p", "no:cacheprovider", "-c", str(REPO_ROOT / "pyproject.toml"), str(probe)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, var: "http://a-collector-that-must-never-be-dialled:4318"},
    )

    assert result.returncode == 0, f"{var} survived into collection:\n{result.stdout}\n{result.stderr}"
