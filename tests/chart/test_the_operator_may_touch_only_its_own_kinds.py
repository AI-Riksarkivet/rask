"""The operator's Kubernetes authority is its own kinds and its lease, nowhere but where it watches (ADR 0235).

It declares tenants at the catalog's doors as its pod's identity; nothing it does needs a workload, a secret or a
configuration object, so a Role that grants one is authority an attacker holding its token would gain for nothing.
"""

from chart_render import render_operator


# The kinds the operator must never be granted: what runs code, carries credentials or reshapes a workload.
FORBIDDEN = {"secrets", "deployments", "services", "jobs", "configmaps"}


def test_the_operators_roles_name_none_of_the_kinds_it_has_no_use_for_and_reach_only_the_namespaces_it_watches() -> None:
    # Two settings, each adding a namespace, as an install's values and a client's own file do; `team-c` is set off.
    docs = render_operator("--set", "watchNamespaces.team-a=true,watchNamespaces.team-c=false", "--set", "watchNamespaces.team-b=true")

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
    # The election runs where the operator runs; a namespace it watches holds its kinds, their status and finalizers to
    # write, and the events it records on them.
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
