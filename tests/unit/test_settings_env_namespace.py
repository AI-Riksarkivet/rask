"""A setting is read only from the environment variable it declares.

With `populate_by_name=True`, pydantic-settings also reads a field `root` from the variable `ROOT`, which any other program
may set. When this test fails, set `env_prefix` on the class. With `populate_by_name=False`, `model_validate` by field name
would silently return the defaults.
"""

import importlib
import os
import sys
from pathlib import Path
from typing import Any, Final
from unittest import mock

import pytest
from pydantic import AliasChoices
from pydantic_settings import BaseSettings


_ROOT = Path(__file__).resolve().parents[2]

#: Every settings class, as the package's directory, the module and the class. A new one must be added here.
_SETTINGS: list[tuple[str, str, str]] = [
    ("services/catalog", "catalog.core.config", "Settings"),
    ("services/maintenance", "maintenance.core.config", "MaintenanceSettings"),
]

_IDS = [f"{m.split('.')[0]}.{c}" for _, m, c in _SETTINGS]

#: Values for the settings that have no default.
_REQUIRED: Final[frozendict[str, str]] = frozendict(
    {
        "LANCE_S3_ACCESS_KEY_ID": "x",
        "LANCE_S3_SECRET_ACCESS_KEY": "x",
        "RASK_DATABASE_HOST": "x",
        "RASK_DATABASE_NAME": "x",
        "RASK_DATABASE_CREDENTIALS_DIR": "x",
        "RASK_DATABASE_ROLE": "rask_catalog",
    }
)

_SENTINEL = "sentinel-value-no-field-would-default-to"


def _load(src: str, module: str, cls: str) -> type[BaseSettings]:
    path = str(_ROOT / src / "src")
    if path not in sys.path:
        sys.path.insert(0, path)
    return getattr(importlib.import_module(module), cls)


def _declared(cls: type[BaseSettings], field_name: str, field: Any) -> set[str]:
    """The variables a field declares, in capitals: its alias, or else the class's `env_prefix` and the field's name."""
    alias = field.validation_alias or field.alias
    if alias is None:
        return {f"{cls.model_config.get('env_prefix', '')}{field_name}".upper()}
    if isinstance(alias, AliasChoices):
        return {str(c).upper() for c in alias.choices}
    return {str(alias).upper()}


def _build(cls: type[BaseSettings], env: dict[str, str]) -> Any:
    """The settings with only `env` and the required values in the environment, or the exception they raise."""
    with mock.patch.dict(os.environ, {**_REQUIRED, **env}, clear=True):
        try:
            return cls()
        except Exception as exc:  # `_reads` needs it: a refused value was read
            return exc


def _reads(cls: type[BaseSettings], name: str, baseline: Any, field_name: str) -> bool:
    """Whether the variable `name` changes the field."""
    got = _build(cls, {name: _SENTINEL})
    if isinstance(got, Exception):
        # Without this variable the settings load, so they read it and refused the value. The message cannot be checked for
        # the value, because pydantic-settings leaves it out for a list or a dict.
        return True
    return getattr(got, field_name) != getattr(baseline, field_name)


@pytest.mark.parametrize(("src", "module", "cls"), _SETTINGS, ids=_IDS)
def test_no_setting_answers_to_a_bare_un_namespaced_env_var(src: str, module: str, cls: str) -> None:
    settings_cls = _load(src, module, cls)
    baseline = _build(settings_cls, {})
    assert not isinstance(baseline, Exception), f"{cls} will not construct with a clean env: {baseline}"

    leaks: list[str] = []
    for field_name, field in settings_cls.model_fields.items():
        declared = _declared(settings_cls, field_name, field)
        bare = field_name.upper()
        if bare in declared:
            continue
        if _reads(settings_cls, bare, baseline, field_name):
            leaks.append(f"{field_name} declares {sorted(declared)} but also answers to ${bare}")

    assert not leaks, (
        f"{cls} has {len(leaks)} field(s) settable through an env var they never declare.\n"
        + "\n".join(f"  - {leak}" for leak in leaks[:12])
        + (f"\n  ... and {len(leaks) - 12} more" if len(leaks) > 12 else "")
        + "\nFix with env_prefix= on the class (NOT populate_by_name=False -- that also breaks"
        " model_validate by field name, silently)."
    )
