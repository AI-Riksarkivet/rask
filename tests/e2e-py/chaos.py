"""Taking one dependency of the release down and bringing it back, for criterion 5's drills (XC-095).

Every action is a `kubectl` call on the cluster the run's KUBECONFIG names, against the release `LANCE_E2E_RELEASE` names
in the namespace `LANCE_E2E_RELEASE_NAMESPACE` names (the current context's when unset). A drill runs only when its run
asks for it (`--chaos`, `tests/e2e-py/conftest.py`), because it takes down what the release it runs against depends on.

AN OUTAGE BEGINS WHEN THE LAST POD IS GONE, not when the scale is accepted: a terminating pod still answers, so a probe
sent before it is gone measures the old pod, not the outage (`docs/agents/lessons.md`). And an outage ENDS in a
`finally`, whatever the drill found: a drill that fails mid-way still hands the release back with what it scaled down
running again.

EACH DEPENDENCY IS TAKEN DOWN THE WAY ITS OUTAGE LOOKS, without destroying what it holds. A store with a volume (the
object store, the bus) and a stateless server (OpenFGA) are scaled to zero. The dev issuer and the dev secret
store keep their state in memory, so a new pod would be a new signing key or an empty store: the issuer's Service is cut
from its pod instead, and the secret store is sealed in place, the outage a Vault-shaped store really has. The catalog
is killed with SIGKILL from inside its container, which reaches uvicorn because the image's tini, not uvicorn, is the
container's PID 1 (LH-313).

The names are the dev fixtures' (`deploy/fixtures`): in production these dependencies are the platform's, and no drill
runs there.
"""

import json
import os
import subprocess
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from typing import Final, Literal

import bus
import requests
from pydantic import BaseModel

from catalog.core.config import CatalogReadBounds
from lakehouse.governed.signing_key import MAX_REFRESH_SECONDS


RELEASE = os.environ.get("LANCE_E2E_RELEASE", "rask")
#: The Kubernetes namespace the release runs in; empty means the current context's.
KUBE_NAMESPACE = os.environ.get("LANCE_E2E_RELEASE_NAMESPACE", "")
#: How long a pod may take to go, or a workload to roll back out, before the drill gives up.
SETTLE_SECONDS = float(os.environ.get("LANCE_E2E_CHAOS_SETTLE_SECONDS", "300"))

#: The release's own workloads.
CATALOG = f"{RELEASE}-catalog"
#: Answers the doors that read or rewrite rows, which the catalog passes on to it.
CATALOG_ROWS = f"{RELEASE}-catalog-rows"
OPENFGA = f"{RELEASE}-openfga"
#: The release's workloads whose own connection to the bus the drills' readings depend on, and which ride out a bus
#: outage in-process (`lakehouse.events.bus`): the catalog announces and follows its control lane, its rows pods announce.
#: The maintenance worker holds a connection of its own too, but a replica in the middle of a pass when the outage
#: outlasts its ack wait ends itself (ADR 0198), so a drill holds it to its consumer delivering again instead.
BUS_CLIENTS = (CATALOG, CATALOG_ROWS)
#: The dev fixtures standing in for the platform's dependencies.
#: The object store's StatefulSet (`deploy/fixtures/rustfs`), which the store drill scales to zero.
STORE = os.environ.get("LANCE_E2E_STORE_WORKLOAD", "rask-rustfs")
BUS = os.environ.get("LANCE_E2E_BUS_WORKLOAD", "rask-nats")
ISSUER = os.environ.get("LANCE_E2E_ISSUER_SERVICE", "rask-dex")
SECRET_STORE = os.environ.get("LANCE_E2E_SECRET_STORE_WORKLOAD", "rask-openbao")

CATALOG_URL = os.environ.get("LANCE_E2E_CATALOG_URL", "").rstrip("/")
STORE_URL = os.environ.get("LANCE_E2E_S3", "").rstrip("/")
#: The catalog's container port (`services.catalog.port`), which its readiness is read on from inside the pod.
CATALOG_PORT = int(os.environ.get("LANCE_E2E_CATALOG_PORT", "2333"))
#: The ConfigMap the chart renders each service's secret store role into (`chart/templates/secret-store-identities.yaml`).
STORE_IDENTITIES = f"{RELEASE}-secret-store-identities"
#: The units a store login's lease is written in (`openbao.identity.tokenTtl`: `<n>s`, `<n>m` or `<n>h`).
_LEASE_UNIT_SECONDS: Final = frozendict({"s": 1.0, "m": 60.0, "h": 3600.0})
#: How long a service's own NATS client goes on reconnecting before it closes for good and the service opens another:
#: `lakehouse.events.bus` sets 10 attempts at the server, 2 s apart, each connect bounded at 2 s.
RECONNECT_WINDOW_SECONDS = 40.0
#: How many times Lance issues a failed listing per dataset open, whatever `client_max_retries` says (measured on
#: pylance 12.0.0, `lakehouse.storage.objectfs.StoreTimeouts`).
LISTINGS_PER_OPEN = 6


def kubectl(*args: str, timeout: float = SETTLE_SECONDS, answers: frozenset[int] = frozenset({0}), stdin: str | None = None) -> str:
    """Run ``kubectl args`` in the release's namespace, writing ``stdin`` to it; its stdout. An exit code outside
    ``answers`` raises, naming the command and what kubectl said, never what it was given on stdin: a command run with
    `exec` may answer with a code of its own, as `bao status` answers 2 for sealed."""
    command = _command(*args)
    done = subprocess.run(command, input=stdin, capture_output=True, text=True, check=False, timeout=timeout)  # noqa: S603 — a fixed tool, argv built here
    assert done.returncode in answers, f"{' '.join(command)} exited {done.returncode}: {done.stderr.strip()[:500]}"
    return done.stdout.strip()


def _command(*args: str) -> list[str]:
    return ["kubectl", *(("--namespace", KUBE_NAMESPACE) if KUBE_NAMESPACE else ()), *args]


class Workload(BaseModel):
    """A Deployment or StatefulSet of the release, as `kubectl` names it."""

    kind: Literal["deployment", "statefulset"]
    name: str

    @property
    def ref(self) -> str:
        return f"{self.kind}/{self.name}"

    def replicas(self) -> int:
        """The replicas its spec asks for."""
        return int(kubectl("get", self.ref, "-o", "jsonpath={.spec.replicas}") or 0)

    def selector(self) -> str:
        """Its pods' label selector, from the spec's `matchLabels`."""
        labels: dict[str, str] = json.loads(kubectl("get", self.ref, "-o", "jsonpath={.spec.selector.matchLabels}"))
        return ",".join(f"{key}={value}" for key, value in sorted(labels.items()))

    def pods(self) -> list[str]:
        """The names of the pods its selector matches, terminating ones included and finished ones not.

        A pod in phase Failed or Succeeded runs no process, and the kubelet leaves one behind after an eviction until
        garbage collection removes it: counted, 17 evicted pods failed every drill after the first on 2026-10-23
        ("still runs a pod after its scale to zero", "runs 2 pods") while each Deployment ran its one replica.
        """
        finished = "status.phase!=Failed,status.phase!=Succeeded"
        return kubectl("get", "pods", "-l", self.selector(), "--field-selector", finished, "-o", "name").split()


def until(holds: Callable[[], bool], failure: str, *, within: float = SETTLE_SECONDS, every: float = 2.0) -> None:
    """Poll ``holds`` until it is true; fail with ``failure`` once ``within`` seconds are spent."""
    deadline = time.monotonic() + within
    while not holds():
        assert time.monotonic() < deadline, f"{failure} within {within:.0f} s"
        time.sleep(every)


def endpoints(service: str) -> list[str]:
    """The addresses of the ready endpoints the Service ``service`` sends to. Read as JSON: a slice with no endpoints
    carries `endpoints: null`, which kubectl's jsonpath cannot filter."""
    slices = json.loads(kubectl("get", "endpointslices", "-l", f"kubernetes.io/service-name={service}", "-o", "json")).get("items") or []
    return [
        endpoint["addresses"][0]
        for item in slices
        for endpoint in item.get("endpoints") or []
        if (endpoint.get("conditions") or {}).get("ready") and endpoint.get("addresses")
    ]


#: The label a cut Service's selector asks for, which no pod carries.
CUT_LABEL = "rask.dev/chaos-cut"


@contextmanager
def unreachable(service: str) -> Generator[None]:
    """The Service ``service`` sending to no pod: its selector asks for a label no pod carries until its last endpoint is
    gone, then the label is taken out of the selector again and its endpoints come back. The pods behind it keep running,
    and keep what they hold in memory: a dev issuer's signing key, a dev store's contents."""
    assert endpoints(service), f"service/{service} sends to no pod already, so cutting it proves nothing"
    kubectl("patch", f"service/{service}", "--type=merge", "-p", json.dumps({"spec": {"selector": {CUT_LABEL: "unreachable"}}}))
    try:
        until(lambda: not endpoints(service), f"service/{service} still sends to a pod after its cut")
        yield
    finally:
        kubectl("patch", f"service/{service}", "--type=merge", "-p", json.dumps({"spec": {"selector": {CUT_LABEL: None}}}))
        until(lambda: bool(endpoints(service)), f"service/{service} sends to no pod after its cut was undone")


def restarted(workload: Workload) -> None:
    """``workload`` rolled onto new pods, returning once the old ones are gone: a pod that is draining still answers."""
    old = set(workload.pods())
    kubectl("rollout", "restart", workload.ref)
    kubectl("rollout", "status", workload.ref, f"--timeout={SETTLE_SECONDS:.0f}s")
    until(lambda: not old & set(workload.pods()), f"{workload.ref}'s old pods are still running after its restart")


@contextmanager
def scaled_to_zero(workload: Workload) -> Generator[None]:
    """``workload`` with no pod: scaled to zero until every pod of it is gone, then back to the replicas it had and rolled
    out again."""
    replicas = workload.replicas()
    assert replicas > 0, f"{workload.ref} already runs no pod, so taking it down proves nothing"
    kubectl("scale", workload.ref, "--replicas=0")
    try:
        until(lambda: not workload.pods(), f"{workload.ref} still runs a pod after its scale to zero")
        yield
    finally:
        kubectl("scale", workload.ref, f"--replicas={replicas}")
        kubectl("rollout", "status", workload.ref, f"--timeout={SETTLE_SECONDS:.0f}s")


def killed(workload: Workload, *, container: str) -> None:
    """The process ``container`` runs in each of ``workload``'s pods killed with SIGKILL, returning once the kubelet has
    restarted each container and each pod is Ready again. Every replica is killed, so no pod is left to answer for the
    workload while it is down: the catalog runs at least two (its autoscaler's `minReplicas`).

    The signal is sent from inside the container, by its own uid, to the one process whose command line names uvicorn
    and is not the container's PID 1: the kernel drops a SIGKILL sent to a namespace's PID 1 from inside it, which is why
    the image's tini must be PID 1 (LH-313). The kill fails the drill unless it found exactly one such process.

    The exec answers 0 or 137: the killed uvicorn takes tini and the container down, and the runtime kills the exec'd
    `python` with it when that lands before it exits (measured on CI run 39742245075). The restart that follows is the
    proof the kill landed, since a kill that never happened restarts nothing.
    """
    pods = [pod.removeprefix("pod/") for pod in workload.pods()]
    assert pods, f"{workload.ref} runs no pod, so killing it proves nothing"
    restarts = {pod: _restarts(pod, container) for pod in pods}
    script = (
        "import os, signal\n"
        "me = os.getpid()\n"
        "hits = []\n"
        "for pid in filter(str.isdigit, os.listdir('/proc')):\n"
        "    if int(pid) in (1, me):\n"
        "        continue\n"
        "    try:\n"
        "        cmdline = open(f'/proc/{pid}/cmdline', 'rb').read()\n"
        "    except OSError:\n"
        "        continue\n"
        "    if b'uvicorn' in cmdline:\n"
        "        hits.append(int(pid))\n"
        "assert len(hits) == 1, f'expected one uvicorn process, found {hits}'\n"
        "os.kill(hits[0], signal.SIGKILL)\n"
    )
    for pod in pods:
        kubectl("exec", pod, "-c", container, "--", "python", "-c", script, answers=frozenset({0, 137}))
    for pod in pods:
        until(lambda pod=pod: _restarts(pod, container) > restarts[pod], f"{pod}'s {container} was not restarted after its kill")
        kubectl("wait", f"pod/{pod}", "--for=condition=Ready", f"--timeout={SETTLE_SECONDS:.0f}s")


def _restarts(pod: str, container: str) -> int:
    return int(kubectl("get", "pod", pod, "-o", f"jsonpath={{.status.containerStatuses[?(@.name=='{container}')].restartCount}}") or 0)


def container_restarts(deployments: Iterable[str]) -> dict[str, dict[str, int]]:
    """How often each container of each pod of the release's Deployments ``deployments`` has restarted, keyed by pod and
    container: a pod replaced shows as a pod gone and another come, a container restarted as a count gone up."""
    found: dict[str, dict[str, int]] = {}
    for name in deployments:
        selector = Workload(kind="deployment", name=name).selector()
        listed = json.loads(kubectl("get", "pods", "-l", selector, "--field-selector", "status.phase!=Failed,status.phase!=Succeeded", "-o", "json"))
        for pod in listed.get("items") or []:
            statuses = (pod.get("status") or {}).get("containerStatuses") or []
            found[pod["metadata"]["name"]] = {status["name"]: int(status.get("restartCount") or 0) for status in statuses}
    return found


@contextmanager
def sealed_store() -> Generator[None]:
    """The dev secret store sealed in place, then unsealed with the key its seed keeps.

    The store is in memory, so sealing keeps every value it holds, where a new pod would mint every signing pair and the
    bus's trust root again (`docs/OPERATORS.md` § 6). Its seed initialized it and keeps the unseal key on a memory volume
    (the seed container's `STORE_KEYS`), and the seal is refused unless that key is there, so a drill can never leave the
    store sealed for good. The key is read into this process and reaches `bao` on the exec's stdin, never as an argument,
    so no process listing and no failed call's message carries it.
    """
    workload = Workload(kind="deployment", name=SECRET_STORE)
    pods = workload.pods()
    assert len(pods) == 1, f"{workload.ref} runs {len(pods)} pods; the seal drill expects one"
    pod = pods[0].removeprefix("pod/")
    keys = kubectl("get", "pod", pod, "-o", "jsonpath={.spec.containers[?(@.name=='seed')].env[?(@.name=='STORE_KEYS')].value}")
    assert keys, f"{pod}'s seed names no STORE_KEYS, so a sealed store could not be unsealed again; not sealing it"
    unseal_key = kubectl("exec", pod, "-c", "seed", "--", "cat", f"{keys}/unseal-key").strip()
    assert unseal_key, f"{pod}'s seed keeps no unseal key, so a sealed store could not be unsealed again; not sealing it"
    kubectl("exec", pod, "-c", "seed", "--", "bao", "operator", "seal")
    try:
        until(lambda: _sealed(pod), f"{pod} did not seal")
        yield
    finally:
        kubectl("exec", "-i", pod, "-c", "seed", "--", "bao", "write", "-format=json", "sys/unseal", "key=-", stdin=unseal_key)
        kubectl("wait", f"pod/{pod}", "--for=condition=Ready", f"--timeout={SETTLE_SECONDS:.0f}s")


def _sealed(pod: str) -> bool:
    """Whether the store in ``pod`` reports itself sealed. `bao status` exits 2 for a sealed store and 0 for an unsealed
    one, with the same JSON either way."""
    status: dict[str, object] = json.loads(kubectl("exec", pod, "-c", "seed", "--", "bao", "status", "-format=json", answers=frozenset({0, 2})))
    return status.get("sealed") is True


def signer_drop_seconds() -> float:
    """How long the catalog may go on signing once its secret store stops answering, on this release.

    A signer keeps the key it holds while its store does not answer, for as long as the login the store last admitted
    it under stands (`lakehouse.governed.signing_key`, ADR 0203), and hears that the login has run out at its next
    re-read of the key, at most `MAX_REFRESH_SECONDS` later. So the bound is one whole lease, one re-read and the slack
    of that read failing. The lease is the release's own (`openbao.identity.tokenTtl`), read off the role the chart
    rendered for the catalog.
    """
    role: dict[str, object] = json.loads(kubectl("get", "configmap", STORE_IDENTITIES, "-o", f"jsonpath={{.data.role-{CATALOG}\\.json}}"))
    lease = str(role["token_ttl"])
    return float(lease[:-1]) * _LEASE_UNIT_SECONDS[lease[-1]] + MAX_REFRESH_SECONDS + 60.0


def catalog_signing() -> set[bool]:
    """What the readiness of each pod of the catalog and of its rows Deployment says of its signing key, read from inside
    the pod: off the Service, which drops a pod that holds none. ``{True}`` is every pod signing, ``{False}`` none."""
    probe = (
        "import json, urllib.error, urllib.request\n"
        "try:\n"
        f"    body = urllib.request.urlopen('http://127.0.0.1:{CATALOG_PORT}/readyz', timeout=5).read()\n"
        "except urllib.error.HTTPError as error:\n"
        "    body = error.read()\n"
        "print(json.dumps(json.loads(body).get('components') or {}))\n"
    )
    pods = [pod for name in (CATALOG, CATALOG_ROWS) for pod in Workload(kind="deployment", name=name).pods()]
    return {"signing" not in json.loads(kubectl("exec", pod, "-c", "catalog", "--", "python", "-c", probe)) for pod in pods}


@contextmanager
def one_pod(deployment: str) -> Generator[str]:
    """The base URL of the doors of one of ``deployment``'s pods, off its Service, which drops a pod that is not ready."""
    pods = Workload(kind="deployment", name=deployment).pods()
    assert pods, f"deployment/{deployment} runs no pod"
    command = _command("port-forward", "--address=127.0.0.1", pods[0], f":{CATALOG_PORT}")
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as forward:  # noqa: S603 — a fixed tool, argv built here
        try:
            # `Forwarding from 127.0.0.1:<port> -> 2333`, or nothing when kubectl gave up.
            address = (forward.stdout.readline() if forward.stdout else "").removeprefix("Forwarding from ").partition(" ")[0]
            assert address, f"kubectl forwarded no port to {pods[0]}"
            yield f"http://{address}"
        finally:
            forward.terminate()


def held(holds: Callable[[], bool], failure: str, *, steady: float, within: float = SETTLE_SECONDS, every: float = 2.0) -> None:
    """Poll ``holds`` until it has been true for ``steady`` seconds on end; fail with ``failure`` once ``within`` seconds
    are spent."""
    deadline = time.monotonic() + within
    since: float | None = None
    while since is None or time.monotonic() - since < steady:
        assert time.monotonic() < deadline, f"{failure} within {within:.0f} s"
        since = (time.monotonic() if since is None else since) if holds() else None
        time.sleep(every)


def readiness_period(deployment: str) -> float:
    """How often the kubelet probes the readiness of ``deployment``'s first container (`periodSeconds`, 10 by default)."""
    period = kubectl("get", f"deployment/{deployment}", "-o", "jsonpath={.spec.template.spec.containers[0].readinessProbe.periodSeconds}")
    return float(period or 10)


def catalog_in_rotation() -> bool:
    """Whether the catalog reports itself ready at the address the suites reach it at, and its Service and its rows pods'
    each send to a ready pod. A replica can answer a request while the probes it failed during an outage still take it out
    of rotation, which ends every connection through it, a forward's included, mid-request."""
    try:
        ready = requests.get(f"{CATALOG_URL}/readyz", timeout=5).status_code == 200
    except requests.RequestException:
        return False
    return ready and all(endpoints(service) for service in (CATALOG, CATALOG_ROWS))


def catalog_answers() -> bool:
    """Whether the catalog answers its liveness at the address the suites reach it at."""
    try:
        return requests.get(f"{CATALOG_URL}/livez", timeout=5).status_code == 200
    except requests.RequestException:
        return False


def store_answers() -> bool:
    """Whether the object store is ready to serve S3 at the address the suites reach it at.

    Readiness, not liveness: RustFS answers `/health/live` 200 while its S3 API still answers 503 during start-up
    (`.claude/skills/rask-rustfs/references/operations.md`), so a liveness reading calls the store back before a
    request against it can succeed.
    """
    try:
        return requests.get(f"{STORE_URL}/health/ready", timeout=5).status_code == 200
    except requests.RequestException:
        return False


def bus_answers() -> bool:
    """Whether the bus answers for the stream the catalog's announcements ride: a stream leader exists again."""
    try:
        bus.last_seq("LINEAGE")
    except Exception:  # noqa: BLE001 — any failure is the bus not answering yet
        return False
    return True


def store_outage_answer_bound() -> float:
    """How long a catalog door may take to answer while its object store is gone, from the deployed catalog's own
    metadata-plane bounds.

    The first store call every door makes is on that plane, and one dataset open there issues its listing
    `LISTINGS_PER_OPEN` times, each attempt bounded by the connect and request timeouts. Twice that covers the registry
    read before it and the backoff between attempts.
    """
    deployed = kubectl("get", f"deployment/{CATALOG}", "-o", "jsonpath={.spec.template.spec.containers[?(@.name=='catalog')].env}")
    env = {item["name"]: item.get("value", "") for item in json.loads(deployed or "[]")}
    bounds = CatalogReadBounds.model_validate({name: value for name, value in env.items() if name.startswith("LANCE_STORE_")})
    each = bounds.store_timeouts
    per_call = (each.max_retries + 1) * max(each.connect_s, each.request_s)
    return 2 * LISTINGS_PER_OPEN * per_call
