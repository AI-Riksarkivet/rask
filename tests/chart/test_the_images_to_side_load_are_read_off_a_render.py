"""`scripts/side_loaded_images.py` finds, in a render, every image a kind stack must build and load onto its node.

With `image.localImages=true` such an image is in no registry, so one the script misses leaves its pod unable to start.
"""

from types import ModuleType

import pytest

from tests.script_module import script


@pytest.fixture
def side_loaded_images(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/side_loaded_images.py`."""
    return script("side_loaded_images", monkeypatch)


def test_a_reference_the_chart_quotes_is_still_found(side_loaded_images: ModuleType) -> None:
    """The chart's templates quote every image, so the quoted form is the one a real render holds."""
    render = 'spec:\n  containers:\n    - image: "gateway:dev"\n    - image: bare-stem:dev\n'
    assert side_loaded_images.side_loaded(render, "dev") == ["bare-stem:dev", "gateway:dev"]


def test_a_workload_scaled_to_zero_asks_the_node_for_no_image(side_loaded_images: ModuleType) -> None:
    """The same image named by a workload that does run is still asked for."""
    render = (
        "kind: Deployment\nspec:\n  replicas: 0\n  template:\n    spec:\n      containers:\n"
        '        - image: "scaled-to-zero:dev"\n        - image: "lance-rest-catalog:dev"\n'
        "---\nkind: Deployment\nspec:\n  replicas: 1\n  template:\n    spec:\n      containers:\n"
        '        - image: "lance-rest-catalog:dev"\n'
        "---\nkind: Job\nspec:\n  template:\n    spec:\n      containers:\n"
        '        - image: "one-shot:dev"\n'
    )
    assert side_loaded_images.side_loaded(render, "dev") == ["lance-rest-catalog:dev", "one-shot:dev"]


def test_an_image_that_is_not_ours_is_left_alone(side_loaded_images: ModuleType) -> None:
    """`busybox` and `nats` name no registry either, so the tag is what tells ours apart."""
    render = (
        "spec:\n"
        "  containers:\n"
        '    - image: "busybox:1.36"\n'
        '    - image: "nats:2.14.2-alpine"\n'
        '    - image: "registry.k8s.io/kubectl:v1.31.3"\n'
        '    - image: "ghcr.io/org/gateway:dev"\n'
        '    - image: "gateway@sha256:0000000000000000000000000000000000000000000000000000000000000000"\n'
    )
    assert side_loaded_images.side_loaded(render, "dev") == []
