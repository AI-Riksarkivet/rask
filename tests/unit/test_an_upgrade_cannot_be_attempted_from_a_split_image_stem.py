"""`make k3s-up` refuses to upgrade while one image runs in the cluster under two tags.

The chart has one tag for each image, which several workloads share. If somebody moved only one of them to a new tag, the
upgrade would silently put it back. The script runs here against a fake `kubectl`.
"""

import pathlib
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
#: Keeps a real `kubectl` out of reach. The script needs a `python3`, which CI's image does not have in `/usr/bin`.
_MINIMAL_PATH = f"{pathlib.Path(sys.executable).parent}:/usr/bin:/bin"

PINS = REPO / "scripts" / "k3s-pins.sh"


def test_a_split_stem_is_refused_with_both_tags_named(tmp_path: Path) -> None:
    """The message names both tags and the workloads on each, which the operator needs to bring them back to one."""
    fake = tmp_path / "_fake_kubectl_split_stem.sh"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "cat <<'JSON'\n"
        '{"items":[\n'
        '{"metadata":{"name":"rask-catalog"},"spec":{"template":{"spec":{"containers":['
        '{"image":"localhost:5000/lance-rest-catalog:tag-new"}]}}}},\n'
        '{"metadata":{"name":"rask-maintenance-worker"},"spec":{"template":{"spec":{"containers":['
        '{"image":"localhost:5000/lance-rest-catalog:tag-old"}]}}}}\n'
        "]}\nJSON\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    done = subprocess.run(  # noqa: S603
        ["bash", str(PINS), "--check-only"],
        capture_output=True,
        text=True,
        env={"PATH": _MINIMAL_PATH, "KUBECTL": str(fake), "KUBECONFIG": "/dev/null"},
        cwd=REPO,
        timeout=60,
    )

    assert done.returncode == 1, f"a split stem was accepted (rc={done.returncode}); stdout={done.stdout!r} stderr={done.stderr!r}"
    for expected in ("lance-rest-catalog", "tag-new", "tag-old", "rask-catalog", "rask-maintenance-worker"):
        assert expected in done.stderr, f"the refusal does not name {expected!r}, so it cannot be acted on: {done.stderr!r}"


def test_a_converged_estate_passes_and_says_so(tmp_path: Path) -> None:
    """Two workloads may run `rustfs/rustfs` under different tags, because it is not one of this repository's images.

    The script tells its own images by the registry in front of the name, and `rustfs/` is not one.
    """
    fake = tmp_path / "_fake_kubectl_converged.sh"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "cat <<'JSON'\n"
        '{"items":[\n'
        '{"metadata":{"name":"rask-catalog"},"spec":{"template":{"spec":{"containers":['
        '{"image":"localhost:5000/lance-rest-catalog:tag-one"}]}}}},\n'
        '{"metadata":{"name":"rask-maintenance-worker"},"spec":{"template":{"spec":{"containers":['
        '{"image":"localhost:5000/lance-rest-catalog:tag-one"}]}}}},\n'
        '{"metadata":{"name":"rask-rustfs"},"spec":{"template":{"spec":{"containers":['
        '{"image":"rustfs/rustfs:1.0.1"}]}}}},\n'
        '{"metadata":{"name":"upstream-store"},"spec":{"template":{"spec":{"containers":['
        '{"image":"rustfs/rustfs:1.0.0-alpha.60"}]}}}}\n'
        "]}\nJSON\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    done = subprocess.run(  # noqa: S603
        ["bash", str(PINS), "--check-only"],
        capture_output=True,
        text=True,
        env={"PATH": _MINIMAL_PATH, "KUBECTL": str(fake), "KUBECONFIG": "/dev/null"},
        cwd=REPO,
        timeout=60,
    )

    assert done.returncode == 0, f"a converged estate was refused: stderr={done.stderr!r}"
    assert "converged" in done.stderr, f"a silent pass reads exactly like a check that did not run: {done.stderr!r}"
