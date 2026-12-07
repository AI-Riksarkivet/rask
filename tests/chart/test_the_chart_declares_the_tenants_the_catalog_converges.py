"""What the chart renders of `catalog.declared` is a declaration the catalog reads ([[XC-213]], ADR 0206).

The chart and the catalog meet at one file: the ConfigMap `<release>-catalog-declaration`, mounted where
`LANCE_DECLARATION_FILE` names it. So the gate reads the render through the catalog's own model: a declaration the
model refuses would converge nothing on a deployed estate and report it only in the catalog's log.
"""

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from catalog.services.declaration import Declaration, DeclaredEstate, DeclaredEstateRole, DeclaredGrant, DeclaredProject, DeclaredWarehouse
from tests.chart.chart_render import DEFAULT_ARGS, render


PIPELINE = "kubernetes~system:serviceaccount:default:pipeline"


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


def test_a_fresh_install_declares_the_bootstrap_admin_over_the_estate_and_its_default_project() -> None:
    """The release's own services' roles on the estate root are declared beside the person ([[XC-011]]): no hook writes
    either, so the catalog, which converges the declaration, is the only writer of the estate's first grants."""
    declared = _declaration("--set-string", "auth.bootstrapAdmin=dex~alice")

    assert declared == Declaration(
        projects=[DeclaredProject(id="default", admins=["dex~alice"])],
        estate=DeclaredEstate(
            admins=["dex~alice"],
            roles=[
                DeclaredEstateRole(relation=relation, principal=_account(component))
                for component, relation in (
                    ("maintenance", "reclaimer"),
                    ("maintenance", "reconciler"),
                )
            ],
        ),
    )


def test_the_operators_account_holds_the_estate_role_only_where_the_release_declares_it() -> None:
    """The operator is another release, in a namespace of its own, and cannot grant itself authority (ADR 0235): the
    estate declaration names its account for `operator`, and a release that does not enable it names none."""
    enabled = ("--set", "operator.enabled=true", "--set-string", "operator.serviceAccount.name=rask-operator")
    elsewhere = _declaration(*enabled, "--set-string", "operator.serviceAccount.namespace=rask-system")

    held = {(role.relation, role.principal) for role in elsewhere.estate.roles if role.relation == "operator"}
    assert held == {("operator", "kubernetes~system:serviceaccount:rask-system:rask-operator")}
    assert [role for role in _declaration().estate.roles if role.relation == "operator"] == []


def test_the_tenants_of_two_values_files_both_reach_the_catalog_as_declared(tmp_path: Path) -> None:
    """Projects and warehouses are entries keyed by their id, and grants by a name their file chooses, so the install's
    values and a client's own file, written in two repositories, both reach the catalog beside the chart's default
    project ([[XC-221]], XC-229): Helm merges maps and replaces lists, and a replaced list would release the other
    file's warehouses and revoke its grants."""
    ours, theirs = tmp_path / "ours.yaml", tmp_path / "theirs.yaml"
    acme = {"project": "acme", "bucket": "acme-bucket", "delete_profile": {"mode": "soft", "grace_days": 7}, "active": False}
    ours.write_text(
        yaml.safe_dump(
            {
                "catalog": {
                    "declared": {
                        "projects": {"acme": {"admins": ["dex~bob"], "protected": True}},
                        "warehouses": {"acme": acme},
                        "grants": {"pipeline": {"object": "warehouse:acme", "relation": "writer", "principal": PIPELINE}},
                    }
                }
            }
        )
    )
    theirs.write_text(
        yaml.safe_dump(
            {
                "catalog": {
                    "declared": {
                        "projects": {"client": {"admins": ["dex~carol"]}},
                        "warehouses": {"client-out": {"project": "client", "delete_profile": {"mode": "estate"}}},
                        "grants": {"client-writes": {"object": "warehouse:client-out", "relation": "writer", "principal": PIPELINE}},
                    }
                }
            }
        )
    )

    declared = _declaration("-f", str(ours), "-f", str(theirs))

    assert declared.model_copy(update={"estate": DeclaredEstate()}) == Declaration(
        projects=[
            DeclaredProject(id="acme", admins=["dex~bob"], protected=True),
            DeclaredProject(id="client", admins=["dex~carol"]),
            DeclaredProject(id="default"),
        ],
        warehouses=[
            DeclaredWarehouse.model_validate({"id": "acme", **acme}),
            DeclaredWarehouse.model_validate({"id": "client-out", "project": "client", "delete_profile": {"mode": "estate"}}),
        ],
        grants=[
            DeclaredGrant(object="warehouse:client-out", relation="writer", principal=PIPELINE),
            DeclaredGrant(object="warehouse:acme", relation="writer", principal=PIPELINE),
        ],
    )


@pytest.mark.parametrize(
    ("key", "listed"),
    [
        pytest.param("grants", f'[{{"object":"warehouse:acme","relation":"writer","principal":"{PIPELINE}"}}]', id="grants"),
        pytest.param("projects", '[{"id":"acme"}]', id="projects"),
        pytest.param("warehouses", '[{"id":"acme","project":"acme"}]', id="warehouses"),
    ],
)
def test_a_list_of_declared_tenants_is_refused_at_the_render(key: str, listed: str) -> None:
    """A list would replace every other values file's entries, and the catalog releases a project or warehouse and
    revokes a grant the declaration stops naming, so the render refuses the shape and names the key."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _declaration("--set-json", f"catalog.declared.{key}={listed}")

    # Helm names the refused path `catalog.declared.<key>` on 3.16.4 (the Dagger lane's pin) and `/catalog/declared/<key>`
    # on 3.22.0 (measured 2026-12-03): either spelling names the key.
    assert re.search(rf"catalog[./]declared[./]{key}\b", refused.value.stderr), refused.value.stderr
