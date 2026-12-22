"""No rendered document carries a mapping with the same key twice.

A YAML parser keeps the last one and drops the rest without an error, so a second `env:` on a container would ship it
without the first. The check runs in the loader because the parsed mapping no longer shows the duplicate.
"""

import yaml
import yaml.constructor
import yaml.resolver
from test_invariants import _helm_template


class _DuplicateKeyLoader(yaml.SafeLoader):
    """A SafeLoader that refuses a mapping naming the same key twice."""


def _no_duplicates(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen: set[object] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            mark = key_node.start_mark
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r} at line {mark.line + 1}, column {mark.column + 1}", node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_DuplicateKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def test_no_rendered_document_names_a_key_twice() -> None:
    offenders: list[str] = []
    for chunk in _helm_template().split("\n---\n"):
        if not chunk.strip():
            continue
        try:
            yaml.load(chunk, Loader=_DuplicateKeyLoader)  # noqa: S506 — a SafeLoader subclass
        except yaml.constructor.ConstructorError as exc:
            source = next((line for line in chunk.splitlines() if line.startswith("# Source:")), "<unknown source>")
            offenders.append(f"{source}: {exc.problem}")
        except yaml.YAMLError:
            continue  # a parse failure is a different gate's subject

    assert not offenders, "rendered documents carry a duplicate mapping key (the last value wins, the rest vanish):\n" + "\n".join(offenders)
