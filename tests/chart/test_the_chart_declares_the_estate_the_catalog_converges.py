"""The estate declaration the chart renders is one the catalog's own model accepts.

One it refused would converge nothing on a deployed estate, and only the catalog's log would say so.
"""

from typing import Any

from catalog.services.declaration import Declaration, DeclaredEstateRole
from tests.chart.chart_render import DEFAULT_ARGS, render


def _declaration(*extra: str) -> Declaration:
    """The declaration the catalog would read off a release rendered with `extra`, found the way the pod finds it."""
    docs: tuple[dict[str, Any], ...] = render(*DEFAULT_ARGS, *extra)
    (catalog,) = [d for d in docs if d and d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-catalog")]
    spec = catalog["spec"]["template"]["spec"]
    (container,) = [c for c in spec["containers"] if c["name"] == "catalog"]
    path = next(e["value"] for e in container["env"] if e["name"] == "LANCE_DECLARATION_FILE")
    (mount,) = [m for m in container["volumeMounts"] if path.startswith(f"{m['mountPath']}/")]
    (volume,) = [v for v in spec["volumes"] if v["name"] == mount["name"]]
    (config,) = [d for d in docs if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == volume["configMap"]["name"]]
    return Declaration.model_validate_json(config["data"][path.removeprefix(f"{mount['mountPath']}/")])


def _account(component: str) -> str:
    return f"kubernetes~system:serviceaccount:default:rask-sa-{component}"


def test_a_fresh_install_declares_the_bootstrap_admin_and_its_services_over_the_estate() -> None:
    """The declaration is the only source of the estate's first grants, and it names no project."""
    declared = _declaration("--set-string", "auth.bootstrapAdmin=dex~alice")

    assert declared == Declaration(
        admins=["dex~alice"],
        roles=[
            DeclaredEstateRole(relation=relation, principal=_account(component))
            for component, relation in (
                ("maintenance", "reclaimer"),
                ("maintenance", "reconciler"),
            )
        ],
    )


def test_the_operators_account_holds_the_estate_role_only_where_the_release_declares_it() -> None:
    """The operator is a release of its own and cannot grant itself authority over the catalog."""
    enabled = ("--set", "operator.enabled=true", "--set-string", "operator.serviceAccount.name=rask-operator")
    elsewhere = _declaration(*enabled, "--set-string", "operator.serviceAccount.namespace=rask-system")

    held = {(role.relation, role.principal) for role in elsewhere.roles if role.relation == "operator"}
    assert held == {("operator", "kubernetes~system:serviceaccount:rask-system:rask-operator")}
    assert [role for role in _declaration().roles if role.relation == "operator"] == []
