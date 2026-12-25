"""Every uvicorn the chart launches ends its drain before the kubelet's SIGKILL ([[LH-183]]).

After SIGTERM uvicorn stops accepting, waits for the requests in flight, and only then runs the lifespan's
`finally`. `timeout_graceful_shutdown` defaults to `None` (uvicorn 0.51.0, `config.py:230`), so that wait
has no end: one slow request holds the process until SIGKILL at `terminationGracePeriodSeconds`, and the
teardown never runs. The chart renders `--timeout-graceful-shutdown` from the `lifecycle` block that also
sets each pod's grace period and preStop sleep:

    bound = the pod's terminationGracePeriodSeconds - its preStop sleep - lifecycle.teardownSeconds

READ FROM THE RENDER, per container, because each failure this exists for is only visible there: a
template whose bound names another pod's grace, a literal that matches today's defaults, and a uvicorn the
helper never reached. The second overlay moves every lifecycle number, so only a computed bound passes it.
What uvicorn does with the flag once the drain has handed it SIGTERM is proven against a real process in
`packages/lakehouse/tests/test_sigterm_still_stops_the_server.py`.
"""

import re
import select
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

from tests.chart import chart_render
from tests.chart.chart_render import DEFAULT_ARGS, OBSERVABILITY_ARGS, OBSERVABILITY_SETS, REPO, containers, render, render_text
from tests.loopback import free_ports


_FLAG = "--timeout-graceful-shutdown="

#: Workloads whose app arms `lakehouse.process.draining.arm_drain_on_sigterm` (every service the app factory builds, and the
#: issuer mirror in its own lifespan), so the drain hands SIGTERM to THIS uvicorn. A floor: a detection that stopped
#: finding uvicorn must not pass by finding nothing.
_DRAIN_ARMED = frozenset({"Deployment/rask-catalog", "Deployment/rask-catalog-rows", "Deployment/rask-issuer-mirror"})

_DEFAULTS = yaml.safe_load((REPO / "chart" / "values.yaml").read_text(encoding="utf-8"))["lifecycle"]

#: Every lifecycle number moved off its default, the two grace periods apart from each other.
_MOVED = {"terminationGracePeriodSeconds": 61, "maintenanceTerminationGracePeriodSeconds": 97, "preStopSeconds": 3, "teardownSeconds": 7}


#: A drain the maintenance worker pod's grace holds under every overlay here: the render refuses one that pod's grace
#: leaves no room for after preStop and the teardown, and the moved grace leaves 87 s. The worker runs no uvicorn.
_DRAIN = ("--set", "maintenance.queue.drainSeconds=60")


def _overlay(lifecycle: dict[str, int | str]) -> tuple[str, ...]:
    return (*DEFAULT_ARGS, *_DRAIN, *(arg for key, value in lifecycle.items() for arg in ("--set", f"lifecycle.{key}={value}")))


def _runs_uvicorn(container: dict) -> bool:
    return any("uvicorn" in str(part) for part in [*(container.get("command") or []), *(container.get("args") or [])])


def _bounded(docs: tuple[dict, ...]) -> dict[tuple[str, str], tuple[int, int, list[str]]]:
    """`(workload, container) -> (the pod's grace, preStop sleep, --timeout-graceful-shutdown args)` for every uvicorn."""
    grace = {
        f"{doc['kind']}/{doc['metadata']['name']}": doc["spec"]["template"]["spec"].get("terminationGracePeriodSeconds")
        for doc in docs
        if doc.get("kind") == "Deployment"
    }
    found: dict[tuple[str, str], tuple[int, int, list[str]]] = {}
    for workload, name, container in containers(docs):
        if not _runs_uvicorn(container):
            continue
        pre_stop = " ".join(container.get("lifecycle", {}).get("preStop", {}).get("exec", {}).get("command", []))
        sleep = re.search(r"sleep (\d+)", pre_stop)
        assert sleep, f"{workload}/{name} runs uvicorn with no preStop sleep to budget: {pre_stop!r}"
        found[workload, name] = (grace[workload], int(sleep.group(1)), [arg for arg in container.get("args") or [] if arg.startswith(_FLAG)])
    return found


@pytest.mark.parametrize("lifecycle", [{}, _MOVED], ids=["defaults", "every-lifecycle-number-moved"])
def test_every_uvicorn_drains_inside_its_own_pods_grace_period(lifecycle: dict[str, int | str]) -> None:
    if "teardownSeconds" not in lifecycle:
        assert "teardownSeconds" in _DEFAULTS, "values.yaml's lifecycle block budgets no teardownSeconds for the lifespan after uvicorn's drain"
    teardown = int(lifecycle["teardownSeconds"] if "teardownSeconds" in lifecycle else _DEFAULTS["teardownSeconds"])
    bounded = _bounded(render(*_overlay(lifecycle)))

    missing = sorted(_DRAIN_ARMED - {workload for workload, _ in bounded})
    assert not missing, f"{missing} arm the SIGTERM drain but no uvicorn container was found in them"

    wrong = {
        f"{workload}/{name}": f"grace {grace}s, preStop {pre_stop}s, args {args}"
        for (workload, name), (grace, pre_stop, args) in bounded.items()
        if args != [f"{_FLAG}{grace - pre_stop - teardown}"]
    }
    assert not wrong, (
        f"expected exactly one {_FLAG}<grace - preStop - {teardown}s teardown> per uvicorn, derived from its own pod: {wrong}. "
        "Without it one slow request holds the process until SIGKILL and the lifespan teardown never runs."
    )
    assert all(grace - pre_stop - teardown > 0 for grace, pre_stop, _ in bounded.values())


#: Each service whose doors answer at a deadline, and the variable that carries it (ADR 0203).
_DEADLINES = dict.fromkeys(("Deployment/rask-catalog", "Deployment/rask-catalog-rows"), "LANCE_REQUEST_DEADLINE_SECONDS")


@pytest.mark.parametrize("deadline", [None, 45], ids=["default-deadline", "deadline-moved"])
def test_a_door_answered_at_its_deadline_ends_inside_its_pods_grace(deadline: int | None) -> None:
    """Every door is answered by its deadline (ADR 0203), and it works in a thread that uvicorn's bound does not interrupt
    and only the kubelet's SIGKILL ends. So the drain of a pod whose doors answer at a deadline lasts that deadline: a
    shorter one lets a rollout or an eviction kill a write that would have been answered."""
    sets = () if deadline is None else ("--set", f"catalog.requestDeadlineSeconds={deadline}")
    docs = render(*_overlay({}), *sets)
    bounded = _bounded(docs)
    envs = {
        workload: {env["name"]: env.get("value") for env in container.get("env") or []}
        for workload, _, container in containers(docs)
        if workload in _DEADLINES and _runs_uvicorn(container)
    }

    drains = {workload: int(args[0].removeprefix(_FLAG)) for (workload, _), (_, _, args) in bounded.items() if workload in _DEADLINES}
    assert drains == {workload: int(envs[workload][variable]) for workload, variable in _DEADLINES.items()}


_OUT_OF_BUDGET = "lifecycle: need 0 <= teardownSeconds < grace - preStopSeconds"


@pytest.mark.parametrize(
    ("lifecycle", "refusal"),
    [({"teardownSeconds": 35}, _OUT_OF_BUDGET), ({"teardownSeconds": -1}, _OUT_OF_BUDGET), ({"teardownSeconds": "null"}, "lifecycle.teardownSeconds")],
    ids=["zero-bound", "negative-teardown", "teardown-unset"],
)
def test_a_lifecycle_that_leaves_no_drain_refuses_to_render(lifecycle: dict[str, int | str], refusal: str) -> None:
    """A bound of zero (40 - 5 - 35 on the 40s pods) makes uvicorn cancel every request in flight at
    SIGTERM. A negative teardown renders a bound that ends after the kubelet's SIGKILL, so the teardown
    it budgets for never runs. An unset teardown (an upgrade that reused a release older than the key)
    silently spends the teardown's time on requests. All three must fail the render, not the rollout."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_text(*_overlay(lifecycle))
    assert refusal in refused.value.stderr, refused.value.stderr


#: What a uvicorn container's command line begins with: uvicorn itself, or the tracer that execs it.
_LAUNCHERS = {"uvicorn", "opentelemetry-instrument"}


@pytest.mark.parametrize(
    "docs",
    [
        pytest.param(lambda: render(*_overlay({})), id="observability-off"),
        pytest.param(lambda: render(*_overlay({}), *(arg for item in OBSERVABILITY_SETS for arg in ("--set", item))), id="observability-on"),
    ],
)
def test_every_uvicorn_runs_under_its_images_init_never_as_its_containers_pid_1(docs: Callable[[], tuple[dict, ...]]) -> None:
    """[[LH-313]] Each image's ENTRYPOINT is its tini, and a container's `command` replaces the ENTRYPOINT, so a container
    that sets one makes uvicorn its PID 1. The kernel then drops a signal uvicorn handles no differently from one it does
    not: as PID 1 it lost its closing re-raise of SIGTERM, holding a threaded request 25.1 s past a 3 s bound where off
    PID 1 it ended at 3.9 s (measured 2026-09-28, uvicorn 0.51.0), and a SIGKILL sent from inside its own PID namespace
    never reaches it, so nothing in the pod can kill it. So no container that runs uvicorn sets `command`: it passes
    uvicorn's command line as `args`, which the image's ENTRYPOINT runs. The image's half is proven on the kind lane,
    where XC-095's catalog drill kills the one uvicorn that is not PID 1."""
    found = {
        f"{workload}/{name}": (container.get("command"), (container.get("args") or [None])[0])
        for workload, name, container in containers(docs())
        if _runs_uvicorn(container)
    }

    assert found, "no container runs uvicorn, so this gate checks nothing"
    assert {where: shape for where, shape in found.items() if shape[0] is not None or shape[1] not in _LAUNCHERS} == {}


#: An app that answers every request 200, as a module that names it and one uvicorn calls for it with `--factory`.
_ANSWERS_200 = """
async def app(scope, receive, send):
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body"})

def create_app():
    return app
"""

_SERVER_STARTS_SECONDS = 30


@contextmanager
def _served_as_rendered(container: dict, directory: Path) -> Generator[int]:
    """`_ANSWERS_200` served by the uvicorn command line `container` renders, its own app and address replaced; yields the port."""
    (directory / "answers.py").write_text(_ANSWERS_200)
    [port] = free_ports(1)
    argv = container["args"][container["args"].index("uvicorn") :]
    target = chart_render.uvicorn_target(container)
    app = "answers:create_app" if "--factory" in argv else "answers:app"
    replaced = [app if part == target else part for part in argv if not part.startswith(("--host=", "--port="))]
    command = [sys.executable, "-m", *replaced, "--host=127.0.0.1", f"--port={port}", f"--app-dir={directory}"]
    server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + _SERVER_STARTS_SECONDS
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except ConnectionRefusedError:
                assert server.poll() is None and time.monotonic() < deadline, f"uvicorn did not serve: {command}"
                time.sleep(0.05)
        yield port
    finally:
        server.kill()
        server.wait()


def _answer_to_a_header(port: int, *, size: int, ends: bool) -> bytes:
    """The status line a server on `port` answers one request whose header grows to `size` bytes, sent until it answers,
    or nothing where it keeps the connection open and says nothing; the header `ends` once it is sent whole, or never."""
    piece = b"a" * 4096
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(b"GET / HTTP/1.1\r\nhost: x\r\nconnection: close\r\nx-long: ")
        for _ in range(size // len(piece)):
            client.sendall(piece)
            if select.select([client], [], [], 0.02)[0]:
                break
        else:
            client.sendall(b"\r\n\r\n" if ends else b"")
        try:
            answered = b"".join(iter(lambda: client.recv(65536), b""))
        except TimeoutError:
            return b""
    return answered.split(b"\r\n", 1)[0]


def test_every_uvicorn_refuses_a_header_past_64_kib_while_it_still_arrives(tmp_path: Path) -> None:
    """A header is held in memory until it ends, before any door is asked who sends it, so a server that waits for the
    end lets anyone who reaches the pod fill it. Each server the chart starts answers and closes once it holds 64 KiB of
    one, and takes one of 48 KiB whole: a person's token names every group they are in."""
    answers = {}
    for workload, name, container in containers(render(*_overlay({}))):
        if _runs_uvicorn(container):
            with _served_as_rendered(container, tmp_path) as port:
                answers[f"{workload}/{name}"] = (
                    _answer_to_a_header(port, size=48 * 1024, ends=True),
                    _answer_to_a_header(port, size=1024 * 1024, ends=False),
                )

    refused_unfinished = (b"HTTP/1.1 200 OK", b"HTTP/1.1 400 Bad Request")
    served = ("Deployment/rask-catalog/catalog", "Deployment/rask-catalog-rows/catalog", "Deployment/rask-issuer-mirror/mirror")
    assert answers == dict.fromkeys(served, refused_unfinished)


def test_every_deployment_keeps_each_pod_serving_until_its_replacement_is_ready() -> None:
    """A rollout takes no serving pod away before the pod replacing it is Ready ([[LH-483]]). Kubernetes' default lets a
    quarter of a Deployment's replicas be down at once, which at one replica is nothing and at four is a pod's worth of
    requests refused on every upgrade. Judged on every Deployment rask's own templates render."""
    own = [
        doc
        for doc in render(*DEFAULT_ARGS, *OBSERVABILITY_ARGS)
        if doc.get("kind") == "Deployment" and not str(doc["metadata"].get("labels", {}).get("helm.sh/chart", "")).startswith("openfga")
    ]

    taken_away = {doc["metadata"]["name"]: (doc["spec"].get("strategy") or {}).get("rollingUpdate", {}).get("maxUnavailable") for doc in own}

    assert taken_away == dict.fromkeys(("rask-catalog", "rask-catalog-rows", "rask-console", "rask-issuer-mirror", "rask-maintenance-worker"), 0)
