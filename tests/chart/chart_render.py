"""The `helm template` renders the chart tests share, and the readers of what they hold.

A render is cached by its exact flags and shared between tests, so none may change a document it is handed.
"""

import copy
import functools
import json
import pathlib
import re
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from tests.chart.chart_yaml import FAST_LOADER


REPO = pathlib.Path(__file__).resolve().parents[2]

#: The platform's services as a render names them, and the address its operator states for each in the network policies.
#: Every address is of a documentation range and used once, so none can be mistaken for another peer.
NATS_URL = "tls://bus.example.com:4222"
API_SERVER_CIDR = "192.0.2.10/32"
SECRET_STORE_URL = "https://vault.example.com:8200"
SECRET_STORE_CIDR = "198.51.100.20/32"
OBJECT_STORE_URL = "https://s3.example.com"
OBJECT_STORE_CIDR = "203.0.113.20/32"
ISSUER_URL = "https://auth.example.com/dex"
ISSUER_CIDR = "203.0.113.30/32"
BUS_CIDR = "198.51.100.30/32"
POSTGRES_HOST = "pg.example.com"
POSTGRES_CIDR = "198.51.100.40/32"

#: What the platform must already provide, without which the chart refuses to render: the External Secrets Operator's APIs,
#: the bus, the Gateway the routes attach to, and the egress its operator states.
PREREQ_ARGS: tuple[str, ...] = (
    "--api-versions", "external-secrets.io/v1/ExternalSecret",
    "--api-versions", "generators.external-secrets.io/v1alpha1/Password",
    "--api-versions", "generators.external-secrets.io/v1alpha1/VaultDynamicSecret",
    "--set-string", f"nats.url={NATS_URL}",
    "--set-json", 'route.parentRefs=[{"name":"edge","namespace":"edge-system"}]',
    "--set-json", f'networkPolicy.apiServerEgress=[{{"to":[{{"ipBlock":{{"cidr":"{API_SERVER_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":6443}}]}}]',
    "--set-json", 'observability.export.egress=[{"to":[{"ipBlock":{"cidr":"203.0.113.10/32"}}],"ports":[{"protocol":"TCP","port":4318}]}]',
    "--set-json", 'auth.fgaEgress=[{"to":[{"ipBlock":{"cidr":"198.51.100.10/32"}}],"ports":[{"protocol":"TCP","port":443}]}]',
    "--set-json", f'objectStore.egress=[{{"to":[{{"ipBlock":{{"cidr":"{OBJECT_STORE_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":443}}]}}]',
    "--set-json", f'nats.egress=[{{"to":[{{"ipBlock":{{"cidr":"{BUS_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":4222}}]}}]',
    "--set-json", f'auth.oidc.egress=[{{"to":[{{"ipBlock":{{"cidr":"{ISSUER_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":443}}]}}]',
)  # fmt: skip

#: Telemetry export on, which is off by default and needs an endpoint.
OBSERVABILITY_SETS: tuple[str, ...] = ("observability.enabled=true", "observability.export.endpoint=http://otlp.example.com:4318/v1/otlp")
OBSERVABILITY_ARGS: tuple[str, ...] = tuple(arg for value in OBSERVABILITY_SETS for arg in ("--set", value))

#: Every input the chart refuses to render without: the issuer and the prerequisites.
OIDC_ARGS: tuple[str, ...] = (
    "--set-string", f"auth.oidc.issuer={ISSUER_URL}",
    *PREREQ_ARGS,
)  # fmt: skip

#: The local-development overlay: side-loaded images, the object store on.
DEFAULT_ARGS: tuple[str, ...] = ("--set", "image.localImages=true", "--set", "objectStore.enabled=true")

#: The production overlay with the inputs it refuses to render without, as `scripts/prod_render_check.sh` supplies them.
PROD_ARGS: tuple[str, ...] = (
    "-f", str(REPO / "deploy/values-prod.yaml"),
    "--set", "signing.provisioned=true",
    "--set", "nats.auth.provisioned=true",
    "--set", "objectStore.events.provisioned=true",
    "--set-string", "observability.export.endpoint=https://otlp.example.com:4318/v1/otlp",
    "--set-string", "auth.fgaApiUrl=https://fga.example.com",
    "--set-string", "auth.oidc.idpId=corp",
    "--set-string", "auth.bootstrapAdmin=corp~estate-admin",
    "--set-json", 'auth.oidc.connectors={"ldap":"corp"}',
    "--set-string", f"objectStore.externalEndpoint={OBJECT_STORE_URL}",
    "--set-string", f"openbao.externalAddr={SECRET_STORE_URL}",
    "--set-json", f'openbao.egress=[{{"to":[{{"ipBlock":{{"cidr":"{SECRET_STORE_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":8200}}]}}]',
    "--set-string", f"postgres.externalHost={POSTGRES_HOST}",
    "--set-json", f'postgres.egress=[{{"to":[{{"ipBlock":{{"cidr":"{POSTGRES_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":5432}}]}}]',
    # `--set-json`, so a gate's later `--set-json route.hostnames=[]` replaces it: helm applies every `--set` after every `--set-json`.
    "--set-json", 'route.hostnames=["lance.example.com"]',
    "--set", "image.repository=ghcr.io/example/rask",
    "--set-string", "image.tags.lance-rest-catalog=1.2.3",
    "--set-string", "image.tags.web-console=1.2.3",
)  # fmt: skip

#: A cluster whose ServiceAccount issuer anyone may read, as a managed cluster's is.
PUBLIC_SA_ISSUER_URL = "https://oidc.cluster.example.com/id/rask"
PUBLIC_SA_ISSUER_CIDR = "203.0.113.40/32"
PUBLIC_SA_ISSUER_ARGS: tuple[str, ...] = (
    "--set", "auth.serviceAccountIssuerPublic=true",
    "--set-string", f"auth.serviceAccountIssuer={PUBLIC_SA_ISSUER_URL}",
    "--set-json", f'auth.serviceAccountIssuerEgress=[{{"to":[{{"ipBlock":{{"cidr":"{PUBLIC_SA_ISSUER_CIDR}"}}}}],"ports":[{{"protocol":"TCP","port":443}}]}}]',
)  # fmt: skip


def render_chart_text(chart: pathlib.Path, *extra: str) -> str:
    """Helm's raw stdout for the chart at `chart` under `OIDC_ARGS` plus `extra`, uncached.

    For a changed copy of the chart, which a test needs because no `--set` reaches a file the chart reads with
    `.Files.Get`.
    """
    helm = shutil.which("helm") or str(REPO / ".localbin/helm")
    if not pathlib.Path(helm).exists():
        pytest.fail("helm is on neither the PATH nor .localbin: run `make bootstrap`")
    argv = [helm, "template", "rask", str(chart), *OIDC_ARGS, *extra]
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout  # noqa: S603


@functools.cache
def render_text(*extra: str) -> str:
    """Helm's raw stdout for this overlay, with the comments that parsing drops."""
    return render_chart_text(REPO / "chart", *extra)


@functools.cache
def by_source(*extra: str) -> tuple[tuple[str, dict], ...]:
    """`(template, document)` for every manifest the chart's own templates render, the template as Helm's `# Source:`
    header names it (`templates/<file>`); a subchart's documents are left out."""
    found: list[tuple[str, dict]] = []
    for chunk in render_text(*extra).split("\n---\n"):
        source = re.search(r"^# Source: rask/(templates/\S+)", chunk, re.MULTILINE)
        doc = yaml.load(chunk, Loader=FAST_LOADER)  # noqa: S506 — FAST_LOADER is yaml's safe loader (chart_yaml)
        if source and isinstance(doc, dict):
            found.append((source.group(1), doc))
    return tuple(found)


@functools.cache
def render(*extra: str) -> tuple[dict, ...]:
    """Every mapping document the chart renders under `OIDC_ARGS` plus `extra`."""
    return tuple(doc for doc in yaml.load_all(render_text(*extra), Loader=FAST_LOADER) if isinstance(doc, dict))


@functools.cache
def render_fixture(name: str, *extra: str) -> tuple[dict, ...]:
    """Every mapping document a development fixture (`deploy/fixtures/<name>`) renders, as `scripts/fixtures.sh` installs it.

    A fixture whose fixture.env names a `REPO` is fetched from that repository; the others render offline.
    """
    helm = shutil.which("helm") or str(REPO / ".localbin/helm")
    if not pathlib.Path(helm).exists():
        pytest.fail("helm is on neither the PATH nor .localbin: run `make bootstrap`")
    fixture = REPO / "deploy/fixtures" / name
    env = dict(line.split("=", 1) for line in (fixture / "fixture.env").read_text().splitlines() if "=" in line and not line.startswith("#"))
    source = [env["CHART"], "--repo", env["REPO"], "--version", env["VERSION"]] if env.get("REPO") else [str(fixture / env["CHART"])]
    values = ["-f", str(fixture / "values.yaml")] if (fixture / "values.yaml").is_file() else []
    argv = [helm, "template", env["RELEASE"], *source, "--namespace", env["NAMESPACE"], *values, *extra]
    text = subprocess.run(argv, capture_output=True, text=True, check=True).stdout  # noqa: S603
    return tuple(doc for doc in yaml.load_all(text, Loader=FAST_LOADER) if isinstance(doc, dict))


@functools.cache
def render_operator(*extra: str) -> tuple[dict, ...]:
    """Every mapping document the operator's chart renders, with the two values it requires set, plus `extra`."""
    helm = shutil.which("helm") or str(REPO / ".localbin/helm")
    required = ("--set-string", "image.tag=1.2.3", "--set-string", "catalog.url=http://rask-catalog.rask.svc:2333")
    argv = [helm, "template", "rask-operator", str(REPO / "operator/charts/rask-operator"), "--namespace", "rask-operator", *required, *extra]
    text = subprocess.run(argv, capture_output=True, text=True, check=True).stdout  # noqa: S603
    return tuple(doc for doc in yaml.load_all(text, Loader=FAST_LOADER) if isinstance(doc, dict))


def pod_template(doc: dict) -> dict | None:
    """The pod template a rendered workload runs (a Deployment's, StatefulSet's, DaemonSet's or Job's, a CronJob's job's),
    or None for a document that runs no pod."""
    kind = doc.get("kind")
    if kind in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
        return doc["spec"]["template"]
    if kind == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]
    return None


def containers(docs: tuple[dict, ...]) -> list[tuple[str, str, dict]]:
    """`(workload, container_name, container)` for every container of every workload, init containers included."""
    found: list[tuple[str, str, dict]] = []
    for doc in docs:
        template = pod_template(doc)
        if template is None:
            continue
        workload = f"{doc['kind']}/{doc.get('metadata', {}).get('name', '?')}"
        for key in ("initContainers", "containers"):
            for container in template["spec"].get(key) or []:
                found.append((workload, container["name"], container))
    return found


def uvicorn_target(container: dict) -> str | None:
    """The `module:attribute` a container's uvicorn serves, or None for a container that runs no uvicorn."""
    argv = [str(part) for part in [*(container.get("command") or []), *(container.get("args") or [])]]
    if "uvicorn" not in argv:
        return None
    return next((part for part in argv if ":" in part and not part.startswith("-")), None)


def env_of(container: dict) -> dict[str, str]:
    """The container's `name: value` env pairs; a `valueFrom` entry has no value in a render and is left out."""
    return {e["name"]: e["value"] for e in container.get("env") or [] if "value" in e}


def selects(selector: dict, labels: dict[str, str]) -> bool:
    """Whether a label selector (`matchLabels`, `matchExpressions`) matches a pod's labels, as the API server reads it."""
    if any(labels.get(key) != value for key, value in (selector.get("matchLabels") or {}).items()):
        return False
    for expression in selector.get("matchExpressions") or []:
        key, operator, values = expression["key"], expression["operator"], expression.get("values") or []
        held = {"In": key in labels and labels[key] in values, "NotIn": labels.get(key) not in values, "Exists": key in labels}
        if not held.get(operator, key not in labels):
            return False
    return True


#: One static NATS user as the dev OpenBao's seed issues it: `nats_user <name> '<publish,...>' '<subscribe,...>'`.
_NATS_USER = re.compile(r"^\s*nats_user ([a-z0-9][a-z0-9-]*) '([^']*)' '([^']*)'$", re.MULTILINE)
#: A stream the NATS stream Job declares and converges, never a commented-out one.
_STREAM = re.compile(r'^[^\S\n]*declare_stream ([A-Z_]+) "([^"]+)"', re.MULTILINE)
#: A durable consumer the stream Job converges, never a commented-out one.
_CONSUMER = re.compile(r"^[^\S\n]*converge_consumer ([A-Z_]+) ([a-z0-9-]+)$", re.MULTILINE)
#: The config the Job writes for a consumer before it converges it: whole, or behind the start sequence it fills in.
_CONSUMER_CONFIG = re.compile(r"""printf '(?:%s' '|\{"opt_start_seq":%s,%s' "\$START" ')(.+)' > "\$HOME/([A-Z_]+)-([a-z0-9-]+)\.json"$""", re.MULTILINE)
#: The consumers the retire phase spares, and the mark a consumer carries when this release declared it.
_SPARED = re.compile(r'^[^\S\n]*DECLARED="([^"]*)"$', re.MULTILINE)
_MARK = re.compile(r"""^[^\S\n]*MARK='("[^']+")'$""", re.MULTILINE)


def seed_scripts(docs: tuple[dict, ...]) -> dict[str, str]:
    """The dev store's seed scripts rask renders (`<release>-openbao-seed`: `mint.sh`, `open-and-seed.sh`); empty when it renders none."""
    found = [d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("-openbao-seed")]
    return dict(found[0]["data"]) if found else {}


def store_identities(docs: tuple[dict, ...]) -> dict[str, str]:
    """The role and policy of every identity that reads the secret store, which rask renders for any store
    (`<release>-secret-store-identities`: `policy-<role>.json`, `role-<role>.json`); empty when it renders none."""
    found = [d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("-secret-store-identities")]
    return dict(found[0]["data"]) if found else {}


def with_dev_store(docs: tuple[dict, ...]) -> tuple[dict, ...]:
    """rask's render plus the openbao fixture's objects, each container that runs a seed script (`sh /seed/<script>`) given
    that script's text. Unchanged when rask renders no seed."""
    scripts = seed_scripts(docs)
    if not scripts:
        return docs
    store = copy.deepcopy(render_fixture("openbao"))
    for workload in store:
        if workload.get("kind") != "Deployment":
            continue
        pod = workload["spec"]["template"]["spec"]
        for container in [*pod.get("initContainers", []), *pod["containers"]]:
            command = container.get("command") or []
            if len(command) == 2 and command[0] == "sh" and command[1].startswith("/seed/"):
                container["command"] = ["sh", "-c", scripts[command[1].rsplit("/", 1)[1]]]
    return (*docs, *store)


def nats_users(docs: tuple[dict, ...]) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    """Each static NATS user the dev OpenBao's seed issues, as (publish, subscribe) permissions; empty when it issues none."""
    issued: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    for user, publish, subscribe in _NATS_USER.findall(seed_scripts(docs).get("open-and-seed.sh", "")):
        issued[user] = (frozenset(publish.split(",")), frozenset(subscribe.split(",")))
    return issued


def bus_sessions(docs: tuple[dict, ...]) -> dict[str, Any]:
    """The table the bus's signer reads (`<release>-nats-permissions`, `permissions.json`): its audience, its longest
    session and each session user's ServiceAccount, publish and subscribe lists; empty when the render holds none."""
    found = [d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("-nats-permissions")]
    return json.loads(found[0]["data"]["permissions.json"]) if found else {}


def bus_users(docs: tuple[dict, ...]) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    """Every bus user of the render as (publish, subscribe): each session user of the signer's table and each static user
    the dev seed issues (`nats_users`)."""
    sessions = {user: (frozenset(row["publish"]), frozenset(row["subscribe"])) for user, row in (bus_sessions(docs).get("users") or {}).items()}
    return {**nats_users(docs), **sessions}


def jetstream_streams(docs: tuple[dict, ...]) -> dict[str, str]:
    """Each stream the NATS stream Job creates -> the subject filter it captures."""
    found: dict[str, str] = {}
    for workload, _, container in containers(docs):
        if workload.startswith("Job/") and "-nats-stream-" in workload:
            found.update(_STREAM.findall((container.get("command") or [""])[-1]))
    return found


def bus_jobs(docs: tuple[dict, ...]) -> dict[str, str]:
    """The script of each phase of the NATS stream Job: `declare`, which converges every stream and consumer during the
    sync, and `retire`, which removes what the chart declares no longer once the sync is done."""
    found: dict[str, str] = {}
    for workload, _, container in containers(docs):
        if workload.startswith("Job/") and "-nats-stream-" in workload:
            found["retire" if "-nats-stream-retire-" in workload else "declare"] = (container.get("command") or [""])[-1]
    return found


def bus_consumers(docs: tuple[dict, ...]) -> dict[tuple[str, str], dict[str, Any]]:
    """Each durable consumer the stream Job's declare phase converges, by (stream, name), with the config it declares.

    A consumer whose start the Job reads off the bus at run time is declared without one here.
    """
    script = bus_jobs(docs).get("declare", "")
    declared = {(stream, name): json.loads(config if config.startswith("{") else "{" + config) for config, stream, name in _CONSUMER_CONFIG.findall(script)}
    converged = set(_CONSUMER.findall(script))
    if converged != declared.keys():
        raise AssertionError(f"the stream Job converges {sorted(converged)} and writes a config for {sorted(declared)}")
    return declared


def retired_consumers(docs: tuple[dict, ...]) -> tuple[set[tuple[str, str]], str]:
    """What the stream Job's retire phase spares, as (stream, name) pairs, and the mark by which it knows a consumer for
    this release's own."""
    script = bus_jobs(docs).get("retire", "")
    spared, mark = _SPARED.search(script), _MARK.search(script)
    if spared is None or mark is None:
        raise AssertionError("the retire phase names no consumers it spares, or no mark it removes by")
    return {(stream, name) for stream, _, name in (pair.partition("/") for pair in spared.group(1).split())}, mark.group(1)


def captures(subject: str, declared: str) -> bool:
    """Whether the NATS subject pattern `declared` matches `subject`: `*` is one token, a final `>` one or more."""
    wanted, tokens = declared.split("."), subject.split(".")
    for index, token in enumerate(wanted):
        if token == ">":
            return len(tokens) > index
        if index >= len(tokens) or token not in ("*", tokens[index]):
            return False
    return len(tokens) == len(wanted)
