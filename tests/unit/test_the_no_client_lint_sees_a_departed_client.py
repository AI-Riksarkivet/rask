"""The lint that keeps client names out of the lakehouse also knows the clients whose code has left this repository.

`_SUITE` names them in every form a name takes, and also uses the same words as plain English, which must pass.
"""

from pathlib import Path
from types import ModuleType

import pytest

from tests.script_module import script


_SUITE = """\
ACCOUNT = "rask-sa-flows"
IMAGE = "flows:dev"
OBJECT = "rask-ray-compute"
# The job door lives in compute.py, and viewer/api/security.py publishes its deps.
# runners/dummy and frontend/microfrontends/home/src/lib/x.ts are gone, and so is the annotator.
# Data flows through the catalog, and a job's own compute writes it.
INBOX = "rask-sa-notifications"
RELAY = "rask-mailpit"
# The console signs in as `console`'s client rask-console, and a notification rule names no client.
"""


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/lakehouse_names_no_client.py`."""
    return script("lakehouse_names_no_client", monkeypatch)


def test_the_lint_reports_each_place_a_lakehouse_file_names_a_departed_client(gate: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for tree in ("services", "packages", "frontend/console", "deploy/fixtures"):
        (tmp_path / tree).mkdir(parents=True)
    (tmp_path / "frontend/console/package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "frontend/console/inbox.ts").write_text('const BASE = "services/notifications/api";\n', encoding="utf-8")
    suite = tmp_path / "tests/integration/test_names.py"
    suite.parent.mkdir(parents=True)
    suite.write_text(_SUITE, encoding="utf-8")
    (tmp_path / "deploy/values-e2e-suites.yaml").write_text("# the annotator's suite\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_bytes(b"# caf\xe9: the annotator\n")

    assert gate.main(["--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "conftest.py:1: 'annotator'",
        "deploy/values-e2e-suites.yaml:1: 'annotator'",
        "frontend/console/inbox.ts:1: 'services/notifications'",
        "tests/integration/test_names.py:1: 'rask-sa-flows'",
        "tests/integration/test_names.py:2: 'flows:dev'",
        "tests/integration/test_names.py:3: 'rask-ray-compute'",
        "tests/integration/test_names.py:4: 'compute.py'",
        "tests/integration/test_names.py:4: 'viewer/api/'",
        "tests/integration/test_names.py:5: 'runners/dummy'",
        "tests/integration/test_names.py:5: 'microfrontends/home'",
        "tests/integration/test_names.py:5: 'annotator'",
        "tests/integration/test_names.py:7: 'rask-sa-notifications'",
        "tests/integration/test_names.py:8: 'mailpit'",
    ]
