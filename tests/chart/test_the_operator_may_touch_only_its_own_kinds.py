"""The operator's Kubernetes authority is its own kinds, its lease and the events it records, only where it watches.

It does its work at the catalog's doors, so any other kind in its Roles would serve only an attacker holding its token.
"""

import json
import subprocess

import pytest
from chart_render import render_operator


FORBIDDEN = {"secrets", "deployments", "services", "jobs", "configmaps"}


def test_the_operators_roles_name_none_of_the_kinds_it_has_no_use_for_and_reach_only_the_namespaces_it_watches() -> None:
    # Two settings that must merge, as an install's values and a client's own file do.
    docs = render_operator(
        "--set", "watchNamespaces.team-a.projects={team-a-*,shared},watchNamespaces.team-c=false", "--set", "watchNamespaces.team-b.warehouses={b}"
    )

    cluster_wide = [d["kind"] for d in docs if d["kind"] in {"ClusterRole", "ClusterRoleBinding"}]
    roles = {"election" if d["metadata"]["name"] == "rask-operator-election" else d["metadata"]["namespace"]: d for d in docs if d["kind"] == "Role"}
    granted = {
        where: {(resource, verb) for rule in role["rules"] for resource in rule.get("resources", []) for verb in rule["verbs"]} for where, role in roles.items()
    }
    everywhere = set().union(*granted.values())

    assert cluster_wide == []
    assert {resource for resource, _ in everywhere} & (FORBIDDEN | {"*"}) == set()
    assert {verb for _, verb in everywhere} & {"*"} == set()
    assert sorted(roles) == ["election", "rask-operator", "team-a", "team-b"]
    # The release's own namespace is absent because it may declare any id.
    (deployment,) = (d for d in docs if d["kind"] == "Deployment")
    env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert json.loads(env["RASK_WATCH"]) == {
        "team-a": {"projects": ["team-a-*", "shared"], "warehouses": []},
        "team-b": {"projects": [], "warehouses": ["b"]},
    }
    # A namespace named with no lists is admitted to no id, so `true` is refused rather than read as every id.
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_operator("--set", "watchNamespaces.team-d=true")
    assert "watchNamespaces.team-d must map" in refused.value.stderr
    assert {resource for resource, _ in granted["election"]} == {"leases", "events"}
    assert (
        granted["rask-operator"]
        == granted["team-a"]
        == granted["team-b"]
        == {
            *{
                pair
                for kind in ("lakehouseprojects", "lakehousewarehouses", "lakehouseroles", "lakehousegrants")
                for pair in (
                    (kind, "get"),
                    (kind, "list"),
                    (kind, "watch"),
                    (kind, "update"),
                    (kind, "patch"),
                    (f"{kind}/status", "get"),
                    (f"{kind}/status", "update"),
                    (f"{kind}/status", "patch"),
                    (f"{kind}/finalizers", "update"),
                )
            },
            ("events", "create"),
            ("events", "patch"),
        }
    )
