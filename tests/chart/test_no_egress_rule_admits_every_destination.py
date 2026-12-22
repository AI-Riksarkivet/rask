"""With network policies on, no pod may send to an arbitrary destination, and only the pods that dial a platform endpoint may
reach it.

An egress rule with no `to` peers, or with a `/0` block, matches every destination on its ports. The platform's endpoints
lie outside the namespace, so its operator states the address of each.
"""

import json
import re
import subprocess
from collections.abc import Callable
from typing import Final

import pytest
import yaml
from pydantic import BaseModel, ConfigDict

from tests.chart import chart_render
from tests.chart.chart_yaml import FAST_LOADER


_OVERLAYS: dict[str, tuple[str, ...]] = {
    "default": (
        *chart_render.DEFAULT_ARGS, *chart_render.OBSERVABILITY_ARGS,
        "--set", "networkPolicy.enabled=true",
    ),
    "prod": chart_render.PROD_ARGS,
    "managed": (*chart_render.PROD_ARGS, *chart_render.PUBLIC_SA_ISSUER_ARGS),
}  # fmt: skip

_FIRST_PARTY_SOURCE = "rask/templates/"

#: Every list of egress rules the render takes from values, by the overlay that renders the policy reading it.
_STATED_RULES: Final[frozendict[str, tuple[str, ...]]] = frozendict(
    {
        "default": ("networkPolicy.apiServerEgress", "networkPolicy.extraEgress", "observability.export.egress"),
        "prod": ("auth.fgaEgress", "openbao.egress", "objectStore.egress", "nats.egress", "auth.oidc.egress"),
        "managed": ("auth.serviceAccountIssuerEgress",),
    }
)

#: The egress a real deployment on a managed cluster must state.
_UNSTATED_ON_A_REAL_DEPLOYMENT = ("objectStore.egress", "nats.egress", "auth.oidc.egress", "auth.serviceAccountIssuerEgress")


class _Pod(BaseModel):
    """One pod template the release runs, reduced to what says which endpoints it dials."""

    model_config = ConfigDict(frozen=True)

    workload: str
    labels: dict[str, str]
    first_party: bool
    holds_an_api_credential: bool
    env: frozenset[str]
    commands: str


#: Whether a pod dials each platform endpoint, read off its own spec: a token the API server accepts, the store's or the
#: IdP's address in its env, and for the bus a container that names the bus (each service, the stream Job).
_DIALS: Final[frozendict[str, Callable[[_Pod], bool]]] = frozendict(
    {
        "api server": lambda pod: pod.holds_an_api_credential,
        "object store": lambda pod: chart_render.OBJECT_STORE_URL in pod.env,
        "issuer": lambda pod: chart_render.ISSUER_URL in pod.env,
        "service account issuer": lambda pod: chart_render.PUBLIC_SA_ISSUER_URL in pod.env,
        "bus": lambda pod: chart_render.NATS_URL in pod.env or chart_render.NATS_URL in pod.commands,
    }
)


class _Endpoint(BaseModel):
    """A platform endpoint: the address stated for it, the overlays in which it lies outside the namespace, and a workload
    known to dial it."""

    model_config = ConfigDict(frozen=True)

    cidr: str
    overlays: tuple[str, ...]
    known_caller: str


_ENDPOINTS: Final[frozendict[str, _Endpoint]] = frozendict(
    {
        "api server": _Endpoint(cidr=chart_render.API_SERVER_CIDR, overlays=("default", "prod"), known_caller="Deployment/rask-catalog"),
        "object store": _Endpoint(cidr=chart_render.OBJECT_STORE_CIDR, overlays=("prod",), known_caller="Deployment/rask-catalog"),
        "bus": _Endpoint(cidr=chart_render.BUS_CIDR, overlays=("prod",), known_caller="Job/rask-nats-stream-r1"),
        "issuer": _Endpoint(cidr=chart_render.ISSUER_CIDR, overlays=("prod",), known_caller="Deployment/rask-catalog"),
        "service account issuer": _Endpoint(cidr=chart_render.PUBLIC_SA_ISSUER_CIDR, overlays=("managed",), known_caller="Deployment/rask-catalog"),
    }
)


def _documents(*args: str) -> list[tuple[str, dict]]:
    """`(source, document)` for every mapping the chart renders, the source read from Helm's header."""
    found: list[tuple[str, dict]] = []
    for chunk in chart_render.render_text(*args).split("\n---\n"):
        source = re.search(r"^# Source: (\S+)", chunk, re.MULTILINE)
        if source:
            found.extend((source.group(1), doc) for doc in yaml.load_all(chunk, Loader=FAST_LOADER) if isinstance(doc, dict))
    return found


def _holds_an_api_credential(template: dict, accounts: dict[str, dict]) -> bool:
    """A mounted token, or a projected one with no audience: either is presented to the API server."""
    spec = template["spec"]
    account = accounts.get(spec.get("serviceAccountName") or "default") or {}
    if spec.get("automountServiceAccountToken", account.get("automountServiceAccountToken", True)) is not False:
        return True
    return any(
        "serviceAccountToken" in source and "audience" not in source["serviceAccountToken"]
        for volume in spec.get("volumes") or []
        for source in (volume.get("projected") or {}).get("sources") or []
    )


def _pods(*args: str) -> list[_Pod]:
    documents = _documents(*args)
    accounts = {doc["metadata"]["name"]: doc for _, doc in documents if doc.get("kind") == "ServiceAccount"}
    pods: list[_Pod] = []
    for source, doc in documents:
        template = chart_render.pod_template(doc)
        if template is None:
            continue
        containers = [*(template["spec"].get("initContainers") or []), *template["spec"]["containers"]]
        pods.append(
            _Pod(
                workload=f"{doc['kind']}/{doc['metadata']['name']}",
                labels=template["metadata"].get("labels") or {},
                first_party=source.startswith(_FIRST_PARTY_SOURCE),
                holds_an_api_credential=_holds_an_api_credential(template, accounts),
                env=frozenset(value for container in containers for value in chart_render.env_of(container).values()),
                commands=json.dumps([[*(container.get("command") or []), *(container.get("args") or [])] for container in containers]),
            )
        )
    return pods


def _admits_everything(peer: dict) -> bool:
    return str((peer.get("ipBlock") or {}).get("cidr", "")).endswith("/0")


@pytest.mark.parametrize("overlay", sorted(_OVERLAYS))
def test_every_egress_rule_names_the_peers_it_admits(overlay: str) -> None:
    """A pod no policy selects may send anywhere, so each first-party pod must be selected by one. A rule stated in the
    values that names no peer, or every address, is refused at render."""
    policies = [doc for doc in chart_render.render(*_OVERLAYS[overlay]) if doc.get("kind") == "NetworkPolicy"]
    rules = [(policy["metadata"]["name"], rule) for policy in policies for rule in policy["spec"].get("egress") or []]
    governing = [policy["spec"]["podSelector"] for policy in policies if "Egress" in policy["spec"].get("policyTypes", [])]
    ungoverned = [pod.workload for pod in _pods(*_OVERLAYS[overlay]) if pod.first_party and not any(chart_render.selects(s, pod.labels) for s in governing)]
    assert ungoverned == [], f"{overlay}: first-party pods no policy denies egress to: {ungoverned}"

    # The walk reads the isolation layer: default-deny with DNS, the namespace, the API server, the telemetry backend.
    assert len(rules) >= 4, f"{overlay}: only {len(rules)} egress rules rendered"
    unbounded = [f"{name}: {rule}" for name, rule in rules if not rule.get("to") or any(_admits_everything(peer) for peer in rule["to"])]
    assert unbounded == [], f"{overlay}: egress rules that admit every destination on their ports: {unbounded}"

    admitted = []
    for stated in _STATED_RULES[overlay]:
        for rule in ('{"ports":[{"protocol":"TCP","port":443}]}', '{"to":[{"ipBlock":{"cidr":"0.0.0.0/0"}}]}'):
            try:
                chart_render.render_text(*_OVERLAYS[overlay], "--set-json", f"{stated}=[{rule}]")
                admitted.append(f"{stated}={rule}")
            except subprocess.CalledProcessError as refused:
                assert "admits every destination" in refused.stderr, f"{stated}={rule} refused for another reason: {refused.stderr[-400:]}"
    assert admitted == [], f"{overlay}: the render admitted stated rules that reach every destination: {admitted}"


def test_a_real_deployment_that_states_no_egress_to_its_store_bus_and_issuer_is_refused_naming_each() -> None:
    """One message names every missing value, so the operator states them all at once."""
    unstated = [arg for value in _UNSTATED_ON_A_REAL_DEPLOYMENT for arg in ("--set-json", f"{value}=[]")]

    with pytest.raises(subprocess.CalledProcessError) as refused:
        chart_render.render_text(*_OVERLAYS["managed"], *unstated)

    stderr = refused.value.stderr
    assert stderr.count("execution error") == 1, stderr[-1200:]
    assert [value for value in _UNSTATED_ON_A_REAL_DEPLOYMENT if value not in stderr] == [], stderr[-1200:]


@pytest.mark.parametrize(
    ("endpoint", "overlay"),
    [pytest.param(endpoint, overlay, id=f"{endpoint}-{overlay}") for endpoint, wanted in _ENDPOINTS.items() for overlay in wanted.overlays],
)
def test_only_a_pod_that_dials_a_platform_endpoint_may_reach_it(endpoint: str, overlay: str) -> None:
    """Every first-party pod that dials the endpoint is admitted, and no other pod is."""
    wanted = _ENDPOINTS[endpoint]
    peer = {"ipBlock": {"cidr": wanted.cidr}}
    pods = _pods(*_OVERLAYS[overlay])
    selectors = [
        doc["spec"]["podSelector"]
        for doc in chart_render.render(*_OVERLAYS[overlay])
        if doc.get("kind") == "NetworkPolicy" and any(peer in (rule.get("to") or []) for rule in doc["spec"].get("egress") or [])
    ]

    admitted = {pod.workload for pod in pods if any(chart_render.selects(selector, pod.labels) for selector in selectors)}
    callers = {pod.workload for pod in pods if pod.first_party and _DIALS[endpoint](pod)}

    assert wanted.known_caller in callers, f"{endpoint} ({overlay}): callers read as {sorted(callers)}"
    assert (sorted(admitted - callers), sorted(callers - admitted)) == ([], []), (
        f"{endpoint} ({overlay}): admitted and not dialling it, then dialling it and not admitted"
    )


@pytest.mark.parametrize("overlay", sorted(_OVERLAYS))
def test_the_console_pod_dials_nothing_and_is_admitted_on_its_port_from_anywhere(overlay: str) -> None:
    """The console is a static server, reached through the platform's Gateway, whose pods the chart cannot name."""
    docs = chart_render.render(*_OVERLAYS[overlay])
    [labels] = [doc["spec"]["template"]["metadata"]["labels"] for doc in docs if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "rask-console"]
    selecting = [doc for doc in docs if doc.get("kind") == "NetworkPolicy" and chart_render.selects(doc["spec"]["podSelector"], labels)]

    egress = {doc["metadata"]["name"]: doc["spec"]["egress"] for doc in selecting if doc["spec"].get("egress")}
    open_ports = [rule["ports"] for doc in selecting for rule in doc["spec"].get("ingress") or [] if "from" not in rule]
    assert (egress, open_ports) == ({}, [[{"protocol": "TCP", "port": 3000}]])
