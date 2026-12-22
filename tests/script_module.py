"""A script of `scripts/` as a module: the directory is no package, so a test cannot import from it."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest


SCRIPTS: Final = Path(__file__).resolve().parents[1] / "scripts"


def script(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/<name>.py`, imported for the length of the test, able to import the scripts beside it.

    It is registered in `sys.modules` before it runs, because a model in it resolves its annotations there.
    """
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None, f"no script {name}"
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module
