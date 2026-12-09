"""What the chart renders of the estate is a declaration the catalog reads ([[XC-011]], ADR 0235 §3).

The chart and the catalog meet at one file: the ConfigMap `<release>-catalog-declaration`, mounted where
`LANCE_DECLARATION_FILE` names it. So the gate reads the render through the catalog's own model: a declaration the
model refuses would converge nothing on a deployed estate and report it only in the catalog's log.
"""

from typing import Any

from catalog.services.declaration import Declaration, DeclaredEstateRole
from tests.chart.chart_render import DEFAULT_ARGS, render


def _declaration(*extra: str) -> Declaration:
    """The declaration the catalog would read off a release rendered with ``extra``, found the way the pod finds it."""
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
    """The release's own services' roles on the estate root are declared beside the person ([[XC-011]]): no hook writes
    either, so the catalog, which converges the declaration, is the only writer of the estate's first grants. It declares
    no tenant: a fresh catalog holds no project until a lakehouse resource or a door makes one."""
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
    """The operator is another release, in a namespace of its own, and cannot grant itself authority (ADR 0235): the
    estate declaration names its account for `operator`, and a release that does not enable it names none."""
    enabled = ("--set", "operator.enabled=true", "--set-string", "operator.serviceAccount.name=rask-operator")
    elsewhere = _declaration(*enabled, "--set-string", "operator.serviceAccount.namespace=rask-system")

    held = {(role.relation, role.principal) for role in elsewhere.roles if role.relation == "operator"}
    assert held == {("operator", "kubernetes~system:serviceaccount:rask-system:rask-operator")}
    assert [role for role in _declaration().roles if role.relation == "operator"] == []
