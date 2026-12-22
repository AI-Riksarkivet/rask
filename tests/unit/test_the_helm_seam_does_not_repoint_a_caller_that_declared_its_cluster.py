"""`scripts/helm.sh` falls back to the kubeconfig of k3s only for a caller who means that cluster.

A caller names the cluster it means in `RASK_EXPECT_CONTEXT`. Without the check, the script that deploys to a throwaway
kind cluster could upgrade the development release instead. `kubectl` and `helm` are stubs, and HOME is the test's own.
"""

import os
import subprocess
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[2]
_HELM = _ROOT / "scripts" / "helm.sh"

#: Answers a context by kubeconfig, because the script asks the one of k3s which context it has. That is `default`, and any
#: other file has the test's own.
_KUBECTL_STUB = """#!/usr/bin/env bash
if [ "$1 $2" = "config current-context" ]; then
  case "${KUBECONFIG:-}" in
    "$HOME/.kube/k3s.yaml") echo "${STUB_K3S_CONTEXT:-default}"; exit 0 ;;
  esac
  [ -n "${STUB_CONTEXT:-}" ] || exit 1
  echo "$STUB_CONTEXT"
  exit 0
fi
exit 0
"""
#: Writes down the KUBECONFIG it was called with.
_HELM_STUB = """#!/usr/bin/env bash
printf '%s\\n' "${KUBECONFIG:-<unset>}" > "$STUB_KUBECONFIG_SEEN"
exit 0
"""


def _home(tmp_path: Path) -> Path:
    return tmp_path / "home"


def _k3s_kubeconfig(tmp_path: Path) -> Path:
    """Write the kubeconfig of k3s in the test's HOME."""
    kube = _home(tmp_path) / ".kube" / "k3s.yaml"
    kube.parent.mkdir(parents=True)
    kube.write_text("apiVersion: v1\nkind: Config\n")
    return kube


def _run(tmp_path: Path, *args: str, env_extra: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("kubectl", _KUBECTL_STUB), ("helm", _HELM_STUB)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    seen = tmp_path / "kubeconfig-seen"
    env = {
        **{k: v for k, v in os.environ.items() if k not in ("KUBECONFIG", "RASK_EXPECT_CONTEXT")},
        "HOME": str(_home(tmp_path)),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_KUBECONFIG_SEEN": str(seen),
        **env_extra,
    }
    done = subprocess.run(["bash", str(_HELM), *args], cwd=_ROOT, env=env, capture_output=True, text=True, check=False)
    return done, seen.read_text().strip() if seen.exists() else ""


def test_a_declared_caller_keeps_its_own_kubeconfig(tmp_path: Path) -> None:
    """As in CI, where there is a kind cluster and no k3s."""
    kube = tmp_path / "kind.kubeconfig"
    kube.write_text("apiVersion: v1\nkind: Config\n")
    done, seen = _run(
        tmp_path,
        "upgrade",
        "--install",
        "rask",
        "./chart",
        env_extra={"RASK_EXPECT_CONTEXT": "kind-rask", "STUB_CONTEXT": "kind-rask", "KUBECONFIG": str(kube)},
    )

    assert done.returncode == 0, f"a correctly declared caller was refused:\n{done.stderr}"
    assert seen == str(kube), f"the seam repointed a declared caller at {seen!r} instead of its own kubeconfig"


def test_a_declared_caller_with_no_kubeconfig_is_not_handed_the_live_estates(tmp_path: Path) -> None:
    """It is left to the default of `kubectl`."""
    _k3s_kubeconfig(tmp_path)
    done, seen = _run(tmp_path, "upgrade", "rask", "./chart", env_extra={"RASK_EXPECT_CONTEXT": "kind-rask", "STUB_CONTEXT": "kind-rask"})

    assert (done.returncode, seen) == (0, "<unset>"), f"a declared caller was handed the live estate's kubeconfig: {seen!r}\n{done.stderr}"


def test_a_genuine_context_mismatch_is_still_refused(tmp_path: Path) -> None:
    """The caller means one cluster and its kubeconfig points at another."""
    kube = tmp_path / "other.kubeconfig"
    kube.write_text("apiVersion: v1\nkind: Config\n")
    done, _ = _run(
        tmp_path,
        "upgrade",
        "rask",
        "./chart",
        env_extra={"RASK_EXPECT_CONTEXT": "kind-rask", "STUB_CONTEXT": "k3s-live", "KUBECONFIG": str(kube)},
    )

    assert done.returncode != 0, "a declared caller was allowed to mutate the wrong cluster"
    assert "kind-rask" in done.stderr and "k3s-live" in done.stderr, done.stderr


def test_an_unreadable_kubeconfig_says_so_instead_of_blaming_the_context(tmp_path: Path) -> None:
    """Otherwise somebody would look for the wrong context in a file that is not there."""
    done, _ = _run(
        tmp_path,
        "upgrade",
        "rask",
        "./chart",
        env_extra={"RASK_EXPECT_CONTEXT": "kind-rask", "KUBECONFIG": str(tmp_path / "does-not-exist")},
    )

    assert done.returncode != 0
    assert "not readable" in done.stderr, f"the refusal blames the context for a missing file:\n{done.stderr}"


@pytest.mark.parametrize("subcommand", ["template"])
def test_a_read_only_subcommand_still_bypasses_everything(tmp_path: Path, subcommand: str) -> None:
    """`make bootstrap` runs these on a host without a cluster."""
    done, _ = _run(tmp_path, subcommand, env_extra={})

    assert done.returncode == 0, done.stderr


def test_a_caller_declaring_the_context_the_default_serves_still_gets_it(tmp_path: Path) -> None:
    """Scripts that mean the k3s cluster say `RASK_EXPECT_CONTEXT=default` and set no KUBECONFIG."""
    k3s = _k3s_kubeconfig(tmp_path)

    done, seen = _run(
        tmp_path, "upgrade", "rask", "./chart", env_extra={"RASK_EXPECT_CONTEXT": "default", "STUB_CONTEXT": "default", "STUB_K3S_CONTEXT": "default"}
    )

    assert (done.returncode, seen) == (0, str(k3s)), f"a caller declaring the context the default serves was not given it: {seen!r}\n{done.stderr}"


def test_a_caller_that_set_a_kubeconfig_keeps_it_even_when_the_default_would_serve(tmp_path: Path) -> None:
    """Both files have the context the caller named, so only the KUBECONFIG it set tells which cluster it means."""
    _k3s_kubeconfig(tmp_path)
    kube = tmp_path / "mine.kubeconfig"
    kube.write_text("apiVersion: v1\nkind: Config\n")
    done, seen = _run(
        tmp_path,
        "upgrade",
        "rask",
        "./chart",
        env_extra={"RASK_EXPECT_CONTEXT": "default", "STUB_CONTEXT": "default", "STUB_K3S_CONTEXT": "default", "KUBECONFIG": str(kube)},
    )

    assert done.returncode == 0, done.stderr
    assert seen == str(kube), f"an explicitly set kubeconfig was replaced by the default: {seen!r}"
