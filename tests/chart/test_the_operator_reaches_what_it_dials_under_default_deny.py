"""The operator's own egress policy admits it to what it dials and nothing else.

In the lakehouse's namespace the default-deny selects the operator's pod too, and the lakehouse's own policies do not.
"""

import json
import subprocess

import pytest
from chart_render import API_SERVER_CIDR, pod_template, render_operator, selects


_DNS = frozendict(
    {
        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
        "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
    }
)
#: The egress rule stated for each endpoint the operator dials, by the value that states it.
_STATED = frozendict(
    {
        "networkPolicy.apiServerEgress": {"to": [{"ipBlock": {"cidr": API_SERVER_CIDR}}], "ports": [{"protocol": "TCP", "port": 6443}]},
        "catalog.egress": {"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/component": "catalog"}}}], "ports": [{"protocol": "TCP", "port": 2333}]},
        "observability.egress": {"to": [{"ipBlock": {"cidr": "203.0.113.10/32"}}], "ports": [{"protocol": "TCP", "port": 4318}]},
    }
)
_ENABLED = ("--set", "networkPolicy.enabled=true", "--set", "observability.endpoint=https://otlp.example.com")


def _render(**rules: dict) -> tuple[dict, ...]:
    stated = [arg for value, rule in rules.items() for arg in ("--set-json", f"{value}={json.dumps([rule])}")]
    return render_operator(*_ENABLED, *stated)


def test_the_operators_policy_admits_it_to_dns_and_each_peer_its_values_state_and_a_missing_one_is_refused() -> None:
    docs = _render(**_STATED)
    [deployment] = [doc for doc in docs if doc["kind"] == "Deployment"]
    template = pod_template(deployment)
    assert template is not None
    governing = [doc["spec"] for doc in docs if doc["kind"] == "NetworkPolicy" and selects(doc["spec"]["podSelector"], template["metadata"]["labels"])]
    assert [(spec["policyTypes"], spec["egress"]) for spec in governing] == [(["Egress"], [_DNS, *_STATED.values()])]

    with pytest.raises(subprocess.CalledProcessError) as unstated:
        _render()
    assert [value for value in _STATED if value not in unstated.value.stderr] == []

    for value in _STATED:
        for unbounded in ({"ports": [{"protocol": "TCP", "port": 443}]}, {"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}):
            with pytest.raises(subprocess.CalledProcessError) as refused:
                _render(**{**_STATED, value: unbounded})
            assert f"{value}: the " in refused.value.stderr
            assert "admits every destination" in refused.value.stderr
