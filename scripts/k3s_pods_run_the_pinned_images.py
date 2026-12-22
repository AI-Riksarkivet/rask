"""Fail when a live pod runs another tag than `deploy/values-live-pins.yaml` pins, or no pod runs a pinned image.

`make k3s-up` ends with this, because `helm upgrade` can exit 0 and leave a pod on its old image. The pods come as JSON on
standard input. An image the file does not name, a fixture's for one, is not judged.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


class Pins(BaseModel):
    """The pinned tags and digests, by image name."""

    model_config = ConfigDict(frozen=True)

    tags: dict[str, str] = Field(default_factory=dict)
    digests: dict[str, str] = Field(default_factory=dict)

    def expected(self, stem: str) -> str:
        """What a reference to `stem` must end with. A digest wins over a tag, as in the chart."""
        return f"@{self.digests[stem]}" if stem in self.digests else f":{self.tags[stem]}"


def read_pins(text: str) -> Pins:
    """The `image` block of a pins file."""
    return Pins.model_validate(yaml.safe_load(text)["image"])


def stem_of(reference: str) -> str:
    """The image's bare name: `localhost:5000/lance-rest-catalog:abc` is `lance-rest-catalog`."""
    name = reference.rsplit("/", 1)[-1]
    return name.split("@", 1)[0].split(":", 1)[0]


class Container(BaseModel):
    """A container of a pod."""

    name: str
    image: str


class PodSpec(BaseModel):
    """What a pod runs."""

    containers: list[Container]
    init_containers: list[Container] = Field(default_factory=list, alias="initContainers")


class PodMeta(BaseModel):
    """A pod's name, and when its deletion began."""

    name: str
    deletion_timestamp: str | None = Field(default=None, alias="deletionTimestamp")


class PodStatus(BaseModel):
    """A pod's phase."""

    phase: str | None = None


class Pod(BaseModel):
    """One pod of the listing."""

    metadata: PodMeta
    spec: PodSpec
    status: PodStatus = Field(default_factory=PodStatus)

    @property
    def live(self) -> bool:
        """Whether the pod still runs. A finished Job's pod stays listed with its old image."""
        return self.metadata.deletion_timestamp is None and self.status.phase not in {"Succeeded", "Failed"}


class PodList(BaseModel):
    """`kubectl get pods -o json`."""

    items: list[Pod]


def findings(pods: PodList, pins: Pins) -> list[str]:
    """Each container that differs from its pin, and each pinned image no live pod runs."""
    pinned = set(pins.tags) | set(pins.digests)
    seen: set[str] = set()
    problems: list[str] = []
    for pod in (pod for pod in pods.items if pod.live):
        for container in [*pod.spec.init_containers, *pod.spec.containers]:
            stem = stem_of(container.image)
            if stem not in pinned:
                continue
            seen.add(stem)
            if not container.image.endswith(pins.expected(stem)):
                problems.append(f"{pod.metadata.name}/{container.name} runs {container.image}; the pins name {stem}{pins.expected(stem)}")
    problems += [f"no live pod runs {stem}, which the pins name" for stem in sorted(pinned - seen)]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """Read the pod listing from stdin, print each mismatch, and answer 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pins", type=Path, help="the pins file, deploy/values-live-pins.yaml")
    args = parser.parse_args(argv)
    pins = read_pins(args.pins.read_text(encoding="utf-8"))
    problems = findings(PodList.model_validate_json(sys.stdin.read()), pins)
    for problem in problems:
        print(f"!! {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"pods: every live pod runs the image {args.pins} pins for its stem")
    return 0


if __name__ == "__main__":
    sys.exit(main())
