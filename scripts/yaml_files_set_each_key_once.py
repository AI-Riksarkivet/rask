"""Every YAML file the estate is installed from sets each key once: fail on a mapping that names a key twice.

A duplicate key is no YAML error: the parser keeps the last and drops the rest, so an overlay that sets a block twice
installs only the second (docs/agents/lessons.md, "A duplicate YAML key is silent"). The chart's render test reads the
rendered manifest, where helm has already merged the values and the earlier block is gone; this reads the files as
written. The scope is the product chart, the operator's charts and `deploy/` (the overlays, the pins, the fixtures'
values, the tenants, the alert rules), less what is YAML only once rendered (a template) or is upstream's (a vendored
subchart). Run by `make lint` and `dagger call lint`.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml
import yaml.constructor
import yaml.resolver
from _files_under import files_under


ROOT = Path(__file__).resolve().parent.parent

SCOPE = ("chart", "deploy", "operator/charts")
#: A template is YAML only once rendered, and a subchart vendored under a chart's `charts/` is upstream's.
NOT_JUDGED = re.compile(r"(?:^|/)(?:templates/|chart/charts/)")


class _UniqueKeyLoader(yaml.SafeLoader):
    """A SafeLoader that refuses a mapping naming the same key twice."""


def _each_key_once(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    lines: dict[object, int] = {}
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in lines:
            raise yaml.constructor.ConstructorError(None, None, f"key {key!r} set again, after line {lines[key]}", key_node.start_mark)
        lines[key] = key_node.start_mark.line + 1
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _each_key_once)


def judged_files(root: Path) -> list[str]:
    """The YAML files under `SCOPE`, less templates and vendored subcharts."""
    return [name for name in files_under(root, SCOPE) if name.endswith((".yaml", ".yml")) and not NOT_JUDGED.search(name)]


def main(argv: Sequence[str] | None = None) -> int:
    """Print every key a judged file sets twice, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository to judge")
    args = parser.parse_args(argv)
    names = judged_files(args.root)
    if not names:
        print(f"!! no YAML file under {', '.join(SCOPE)}: is {args.root} the repository?", file=sys.stderr)
        return 1
    refused: list[str] = []
    for name in names:
        try:
            list(yaml.load_all((args.root / name).read_text(encoding="utf-8"), Loader=_UniqueKeyLoader))
        except yaml.MarkedYAMLError as error:
            refused.append(f"{name}: {error}")
    for line in refused:
        print(f"!! {line}", file=sys.stderr)
    if refused:
        return 1
    print(f"yaml: {len(names)} files set each key once")
    return 0


if __name__ == "__main__":
    sys.exit(main())
