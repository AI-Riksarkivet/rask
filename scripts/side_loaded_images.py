#!/usr/bin/env python3
"""List the images a chart render needs on the node already, each with the name `dagger-image.sh` builds it by.

    helm template ... | uv run python scripts/side_loaded_images.py --tag dev

With `image.localImages` the chart names rask's images without a registry, so one missing from the node is looked up on
Docker Hub and its pod never starts. Upstream images such as `busybox:1.36` have no registry either, so rask's are told
apart by `--tag`, the value the render had for `image.tag`.
"""

import argparse
import re
import sys
from collections.abc import Iterable, Iterator
from typing import Final

import yaml


#: A name and a tag, with no registry and no digest.
_BARE = re.compile(r"^[a-z0-9][a-z0-9-]*:[A-Za-z0-9][A-Za-z0-9._-]*$")

#: The images whose dockerfile has another name.
_STEMS: Final = frozendict({"lance-rest-catalog": "rest-catalog", "web-console": "frontend"})


def dockerfile_stem(image: str) -> str:
    """The `<stem>` of the `.docker/<stem>.dockerfile` that builds `image`."""
    name = image.split(":")[0]
    return _STEMS.get(name, name)


def _images(node: object) -> Iterator[str]:
    """Every `image:` in a manifest, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "image" and isinstance(value, str):
                yield value
            else:
                yield from _images(value)
    elif isinstance(node, list):
        for value in node:
            yield from _images(value)


def _scaled_to_zero(doc: object) -> bool:
    """Whether a workload has `replicas: 0`, and so needs no image."""
    if not isinstance(doc, dict):
        return False
    spec = doc.get("spec")
    return isinstance(spec, dict) and spec.get("replicas") == 0


def side_loaded_in(docs: Iterable[object], tag: str) -> list[str]:
    """The images tagged `tag` that these parsed manifests need, sorted, each once."""
    suffix = f":{tag}"
    return sorted({image for doc in docs if not _scaled_to_zero(doc) for image in _images(doc) if image.endswith(suffix) and _BARE.match(image)})


def side_loaded(rendered: str, tag: str) -> list[str]:
    """`side_loaded_in` for Helm's output."""
    return side_loaded_in(yaml.safe_load_all(rendered), tag)


def main() -> int:
    parser = argparse.ArgumentParser(description="Side-loaded images in a chart render, read from stdin.")
    parser.add_argument("--tag", required=True, help="the value the render was given for image.tag")
    args = parser.parse_args()
    for image in side_loaded(sys.stdin.read(), args.tag):
        print(f"{image} {dockerfile_stem(image)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
