"""No manifest this chart's own templates render carries a null-valued key, in any overlay CI deploys.

A bare `key:` whose content sits behind a guard renders as null, which lints clean and which an API server may refuse
where it expects a list or a mapping. The overlays are read out of the scripts CI deploys with, since a null may exist
under only one of them. A subchart's documents are upstream's and are left out.
"""

import pathlib
import re

import pytest
import yaml

from tests.chart.chart_render import DEFAULT_ARGS, OIDC_ARGS, render_text
from tests.chart.chart_yaml import FAST_LOADER


REPO = pathlib.Path(__file__).resolve().parents[2]

#: Documents from `rask/templates/...`; a subchart renders under `rask/charts/...`.
_OWN_SOURCE = re.compile(r"^# Source: rask/templates/(\S+)", re.MULTILINE)

#: The scripts whose helm flags CI deploys with.
_STACK_SCRIPTS = ("stack_values.sh",)

#: A shell variable inside a `--set` value. Its stand-in is shaped `<idp-id>~<subject>`, since the render refuses any
#: other `auth.bootstrapAdmin`.
_SHELL_VAR = re.compile(r"\$\{?\w+\}?")


def _overlay_from(script: pathlib.Path) -> tuple[str, ...]:
    """The `--set` / `--set-string` / `--set-json` flags this stack script hands helm."""
    args: list[str] = []
    # The scripts pass a JSON list as a double-quoted value holding escaped quotes, which `"[^"]*"` would cut short.
    pattern = r"""--(set|set-string|set-json)\s+("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\S+)"""
    for flag, raw in re.findall(pattern, script.read_text(encoding="utf-8")):
        value = raw[1:-1] if raw[:1] in "\"'" else raw
        args += [f"--{flag}", _SHELL_VAR.sub("gate~placeholder", value.replace('\\"', '"').replace("\\'", "'"))]
    return tuple(args)


def _overlays() -> list[tuple[str, tuple[str, ...]]]:
    out = [("local-development", tuple(DEFAULT_ARGS))]
    for name in _STACK_SCRIPTS:
        script = REPO / "scripts" / name
        assert script.is_file(), f"{name} no longer exists — this gate names the overlays CI deploys"
        overlay = _overlay_from(script)
        assert overlay, f"{name} hands helm no --set flags — the overlay extraction has drifted"
        out.append((name, overlay))
    return out


def _null_paths(node: object, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}"
            found.append(here) if value is None else found.extend(_null_paths(value, here))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            here = f"{path}[{index}]"
            found.append(here) if value is None else found.extend(_null_paths(value, here))
    return found


def _own_documents(overlay: tuple[str, ...]) -> list[tuple[str, str, dict]]:
    """`(template, kind/name, parsed doc)` for every document this chart's own templates render."""
    out = []
    for chunk in render_text(*overlay, *OIDC_ARGS).split("\n---\n"):
        source = _OWN_SOURCE.search(chunk)
        if not source:
            continue
        doc = next(iter(yaml.load_all(chunk, Loader=FAST_LOADER)), None)
        if not isinstance(doc, dict) or not doc:
            continue
        name = (doc.get("metadata") or {}).get("name") or "<unnamed>"
        out.append((source.group(1), f"{doc.get('kind')}/{name}", doc))
    return out


@pytest.mark.parametrize("label,overlay", _overlays(), ids=lambda v: v if isinstance(v, str) else "")
def test_no_chart_owned_document_carries_a_null_value(label: str, overlay: tuple[str, ...]) -> None:
    offenders = [f"{template} -> {obj}{path}" for template, obj, doc in _own_documents(overlay) for path in _null_paths(doc)]
    assert not offenders, (
        f"under the {label} overlay these chart-owned keys render as YAML null, which an API server "
        f"may refuse as a type error (a CRD's schema does). Emit the key only when it has content, or give "
        f"it an explicit empty value of the right type:\n  " + "\n  ".join(sorted(offenders))
    )
