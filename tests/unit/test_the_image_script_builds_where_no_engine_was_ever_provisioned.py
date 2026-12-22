"""`scripts/dagger-image.sh` builds on a host that has never run `make dagger-engine`, and names the engine it builds on.

The two delivery modes need different things of the repository's engine. --push needs its CONFIG: Dagger speaks HTTPS and
`publish` has no --insecure flag, so the plain-HTTP dev registry is unreachable without it. --out needs no config, only
that a build does not split the BuildKit CACHE across two engines. A cache can be split only where one persists, and a CI
runner has no engine and no state volume, so there the build goes to the engine the CLI provisions itself (`image://`).

The real `dagger-image.sh` and the real `dagger.sh` it calls run in a temporary checkout, whose `dagger.json` names a
release that exists nowhere, so the CLI they reach is the stub kept in its `.localbin`. The container listing is stubbed
first on PATH and answers as a host with no engine running. A `dagger` on PATH fails the call, since the CLI is the
checkout's.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest


_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

#: Records the engine it was given and its arguments, one call a line.
_CLI_STUB = """#!/usr/bin/env bash
printf '%s %s\\n' "$DAGGER_ENGINE" "$*" >> "$STUB_LOG"
"""

_HOST_DAGGER_STUB = """#!/usr/bin/env bash
echo "the dagger on PATH was run" >&2
exit 97
"""

_CONTAINERS_STUB = """#!/usr/bin/env bash
if [[ "$1 $2" == "volume inspect" ]]; then exit "$STUB_VOLUME_ABSENT"; fi
exit 1
"""


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)


def _build(tmp_path: Path, *delivery: str, cache_volume: bool = False, engine: str | None = None) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script for `rest-catalog`, and return how it ended with each call the CLI got."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    for script in ("dagger-image.sh", "dagger.sh"):
        (checkout / "scripts" / script).symlink_to(_SCRIPTS / script)
    (checkout / "dagger.json").write_text(json.dumps({"engineVersion": "v0.0.0-test"}, indent=2))
    _executable(checkout / ".localbin" / "dagger-0.0.0-test", _CLI_STUB)
    _executable(tmp_path / "bin" / "dagger", _HOST_DAGGER_STUB)
    _executable(tmp_path / "bin" / "docker", _CONTAINERS_STUB)

    log = tmp_path / "calls.log"
    env = {name: value for name, value in os.environ.items() if name != "DAGGER_ENGINE"} | {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "STUB_VOLUME_ABSENT": "0" if cache_volume else "1",
        "DAGGER_ENGINE_NAME": "absent-engine",
        "DAGGER_ENGINE_STATE": "absent-state",
    }
    if engine is not None:
        env["DAGGER_ENGINE"] = engine
    command = ["bash", str(checkout / "scripts" / "dagger-image.sh"), "--name", "rest-catalog", *delivery]
    done = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True, check=False)
    return done, log.read_text().splitlines() if log.exists() else []


def test_an_out_build_with_no_engine_and_no_cache_volume_goes_to_the_clis_own_engine(tmp_path: Path) -> None:
    out = tmp_path / "image.tar"
    done, calls = _build(tmp_path, "--out", str(out))

    assert [call.split()[:4] for call in calls] == [["image://", "call", "image", "--name=rest-catalog"]], done.stderr
    assert calls[0].endswith(f" export --path={out}")
    assert done.returncode == 0, done.stderr


def test_an_out_build_is_refused_when_the_stopped_engines_cache_volume_is_there(tmp_path: Path) -> None:
    """The host `make dagger-engine` has run on: a second engine would build cold past a warm cache."""
    done, calls = _build(tmp_path, "--out", str(tmp_path / "image.tar"), cache_volume=True)

    assert calls == []
    assert done.returncode == 1
    assert "absent-state" in done.stderr


def test_a_push_is_refused_without_the_engine_that_holds_the_registry_config(tmp_path: Path) -> None:
    done, calls = _build(tmp_path, "--push", "127.0.0.1:5000/lance-rest-catalog:test")

    assert calls == []
    assert done.returncode == 1
    assert "insecure-registry" in done.stderr


@pytest.mark.parametrize(
    ("delivery", "handed_over"),
    [
        pytest.param(("--out", "image.tar"), "export --path=image.tar", id="out"),
        pytest.param(("--push", "registry.test/lance-rest-catalog:test"), "publish --address=registry.test/lance-rest-catalog:test", id="push"),
    ],
)
def test_the_engine_an_operator_names_is_the_one_the_build_runs_on(tmp_path: Path, delivery: tuple[str, str], handed_over: str) -> None:
    """The cache volume is there and its engine is not, so without the operator's choice both modes are refused."""
    done, calls = _build(tmp_path, *delivery, cache_volume=True, engine="tcp://chosen-by-the-operator:1234")

    assert [call.split()[:4] for call in calls] == [["tcp://chosen-by-the-operator:1234", "call", "image", "--name=rest-catalog"]], done.stderr
    assert calls[0].endswith(f" {handed_over}")
    assert done.returncode == 0, done.stderr
