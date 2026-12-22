"""A chart pinned by the release script runs, with no image value set, exactly the images it was released with."""

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

import yaml
from chart_render import PROD_ARGS, REPO, containers, render_chart_text


DIGESTS: Final = frozendict({"lance-rest-catalog": "sha256:" + "ab" * 32, "web-console": "sha256:" + "cd" * 32})
REGISTRY = "registry.example/owner"


def test_a_released_chart_runs_the_images_it_was_released_with(tmp_path: Path) -> None:
    chart = tmp_path / "chart"
    shutil.copytree(REPO / "chart", chart)

    subprocess.run(
        [sys.executable, str(REPO / "scripts/pin_chart_release.py"), str(chart), "--version", "0.4.0", "--repository", REGISTRY,
         *(arg for image, digest in DIGESTS.items() for arg in ("--digest", f"{image}={digest}"))],
        check=True,
    )  # fmt: skip

    # The production arguments without their own image source, so the images come from the released chart.
    pairs = list(zip(PROD_ARGS[::2], PROD_ARGS[1::2], strict=True))
    rendered = render_chart_text(chart, *(arg for pair in pairs if not pair[1].startswith("image.") for arg in pair))
    docs = tuple(doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict))
    first_party = {c["image"] for _, _, c in containers(docs) if any(image in c["image"] for image in DIGESTS)}
    assert first_party == {f"{REGISTRY}/{image}@{digest}" for image, digest in DIGESTS.items()}
    released = yaml.safe_load((chart / "Chart.yaml").read_text())
    assert (released["version"], released["appVersion"]) == ("0.4.0", "0.4.0")
