"""Every environment variable the chart renders under a settings prefix is one some Python service's settings read.

pydantic-settings drops an unknown variable in silence, so one nothing reads looks like configuration and does nothing. A
name is checked against all the settings classes together, since several share a prefix, so a variable set on the wrong
service is not seen.
"""

import importlib
import pathlib
import pkgutil
import sys

from pydantic_settings import BaseSettings


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from chart_render import containers, uvicorn_target  # noqa: E402
from test_invariants import _rendered_docs  # noqa: E402


#: Names under a settings prefix that a library in the process reads: `LANCE_LOG` is pylance's log filter.
_READ_BY_A_LIBRARY = frozenset({"LANCE_LOG"})


def _app_modules() -> dict[str, bool]:
    """Each module the render runs with uvicorn or `python -m`, and whether importing it builds its app."""
    found: dict[str, bool] = {}
    for _, _, container in containers(tuple(_rendered_docs())):
        argv = [str(part) for part in [*(container.get("command") or []), *(container.get("args") or [])]]
        if "-m" in argv:
            found.setdefault(argv[argv.index("-m") + 1], False)
        if target := uvicorn_target(container):
            found[target.split(":", 1)[0]] = "--factory" not in [*(container.get("command") or []), *(container.get("args") or [])]
    return found


def _settings_classes() -> list[type[BaseSettings]]:
    """Every `BaseSettings` subclass the rendered apps' packages load, a shared library's included.

    A module that builds its app at import is left out.
    """
    apps = _app_modules()
    for package_name in sorted({module.split(".", 1)[0] for module in apps}):
        package = importlib.import_module(package_name)
        for info in pkgutil.walk_packages(getattr(package, "__path__", []), prefix=f"{package_name}."):
            if not apps.get(info.name, False):
                importlib.import_module(info.name)
    found: list[type[BaseSettings]] = []
    pending: list[type[BaseSettings]] = list(BaseSettings.__subclasses__())
    while pending:
        settings_cls = pending.pop()
        found.append(settings_cls)
        pending.extend(settings_cls.__subclasses__())
    return found


def _accepted_names() -> tuple[set[str], set[str]]:
    """The env prefixes the settings classes declare, and every env name any of them accepts."""
    prefixes: set[str] = set()
    names: set[str] = set()
    for settings_cls in _settings_classes():
        prefix = str(settings_cls.model_config.get("env_prefix") or "")
        if prefix:
            prefixes.add(prefix)
        for name, field in settings_cls.model_fields.items():
            names.add(f"{prefix}{name.upper()}")
            names.add(name.upper())
            alias = field.alias or ""
            if alias:
                names.add(alias.upper())
                names.add(f"{prefix}{alias.upper()}")
            choices = getattr(field.validation_alias, "choices", None) or []
            for choice in choices:
                names.add(str(choice).upper())
                names.add(f"{prefix}{str(choice).upper()}")
    assert prefixes, "no settings class with an env_prefix was found in any rendered package, so the gate would pass vacuously"
    return prefixes, names


def _rendered_env() -> list[tuple[str, str]]:
    """`(workload, env name)` for every variable of every rendered container."""
    return [(workload, env["name"]) for workload, _, container in containers(tuple(_rendered_docs())) for env in container.get("env") or []]


def test_no_rendered_env_binds_to_nothing() -> None:
    prefixes, names = _accepted_names()
    unbound: dict[str, set[str]] = {}
    for deployment, env in _rendered_env():
        if env.startswith(tuple(prefixes)) and env not in names and env not in _READ_BY_A_LIBRARY:
            unbound.setdefault(env, set()).add(deployment)

    assert not unbound, (
        "these rendered env vars bind to NO settings field, so nothing reads them and pydantic drops "
        "them silently — a value that looks like configuration and is not: " + "; ".join(f"{env} on {sorted(where)}" for env, where in sorted(unbound.items()))
    )
