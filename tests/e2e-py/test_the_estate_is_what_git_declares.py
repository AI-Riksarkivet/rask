"""Every tenant and grant declared in git stands on the deployed estate.

The rask operator makes the tenants from the resources in the release's namespace (`deploy/tenants/`), and the catalog
itself makes the estate's own grants from the ConfigMap `<release>-catalog-declaration`. The test only reads.
"""

import json

import pytest
from byo_scenario import ADMIN_USER, CATALOG, DEX, Identity, ok
from chaos import RELEASE, kubectl
from pydantic import BaseModel, ConfigDict
from scratch_tenant import tuples_on

from catalog.services.declaration import Declaration, GrantTuple
from lakehouse.governed.fga_ids import user_object


#: The same on every estate (`lakehouse.governed.settings.FgaSettings`).
ESTATE_ROOT, ESTATE_WAREHOUSE = "estate:rask", "warehouse:lance_catalog"

#: The kinds the operator reconciles, as `kubectl get` names them.
KINDS = ("lakehouseprojects", "lakehousewarehouses", "lakehousegrants", "lakehouseroles")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (CATALOG and DEX), reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"),
]


class _Read(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Condition(_Read):
    type: str
    status: str


class Status(_Read):
    conditions: list[Condition] = []
    id: str = ""


class Meta(_Read):
    name: str


class Ref(_Read):
    name: str


class Maintained(_Read):
    retentionDays: int | None = None  # noqa: N815 — the resource's own field name
    cleanupEnabled: bool  # noqa: N815 — the resource's own field name


class ProjectSpec(_Read):
    id: str
    admins: list[str] = []
    maintenancePolicy: Maintained | None = None  # noqa: N815 — the resource's own field name


class WarehouseSpec(_Read):
    id: str
    managedAccess: bool = False  # noqa: N815 — the resource's own field name


class RoleSpec(_Read):
    members: list[str] = []


class GrantTarget(_Read):
    projectRef: Ref | None = None  # noqa: N815 — the resource's own field name
    warehouseRef: Ref | None = None  # noqa: N815 — the resource's own field name


class GrantSpec(_Read):
    target: GrantTarget
    relation: str
    principal: str = ""
    roleRef: Ref | None = None  # noqa: N815 — the resource's own field name


class Resource[S: _Read](_Read):
    kind: str
    metadata: Meta
    spec: S
    status: Status = Status()

    @property
    def ready(self) -> bool:
        return any(c.type == "Ready" and c.status == "True" for c in self.status.conditions)


class Tenants(BaseModel):
    """The tenant resources in the release's namespace."""

    projects: list[Resource[ProjectSpec]]
    warehouses: list[Resource[WarehouseSpec]]
    roles: list[Resource[RoleSpec]]
    grants: list[Resource[GrantSpec]]
    not_ready: list[str]

    def tuples(self) -> set[GrantTuple]:
        """Each tuple the resources ask for. A role's id is the one its resource's status reports."""
        project_ids = {p.metadata.name: p.spec.id for p in self.projects}
        warehouse_ids = {w.metadata.name: w.spec.id for w in self.warehouses}
        role_ids = {r.metadata.name: r.status.id for r in self.roles}
        wanted = {GrantTuple(user=user_object(admin), relation="admin", object=f"project:{p.spec.id}") for p in self.projects for admin in p.spec.admins}
        wanted |= {GrantTuple(user=user_object(member), relation="assignee", object=f"role:{r.status.id}") for r in self.roles for member in r.spec.members}
        for grant in self.grants:
            target = grant.spec.target
            if grant.spec.roleRef is not None:
                user = f"role:{role_ids[grant.spec.roleRef.name]}#assignee"
            else:
                user = user_object(grant.spec.principal)
            if target.projectRef is not None:
                obj = f"project:{project_ids[target.projectRef.name]}"
            else:
                assert target.warehouseRef is not None, f"{grant.metadata.name} targets a namespace, which this module does not read"
                obj = f"warehouse:{warehouse_ids[target.warehouseRef.name]}"
            wanted.add(GrantTuple(user=user, relation=grant.spec.relation, object=obj))
        return wanted


@pytest.fixture(scope="module")
def tenants() -> Tenants:
    read = {kind: json.loads(kubectl("get", kind, "-o", "json"))["items"] for kind in KINDS}
    every = [Resource[_Read].model_validate(item) for items in read.values() for item in items]
    return Tenants(
        projects=[Resource[ProjectSpec].model_validate(item) for item in read["lakehouseprojects"]],
        warehouses=[Resource[WarehouseSpec].model_validate(item) for item in read["lakehousewarehouses"]],
        roles=[Resource[RoleSpec].model_validate(item) for item in read["lakehouseroles"]],
        grants=[Resource[GrantSpec].model_validate(item) for item in read["lakehousegrants"]],
        not_ready=sorted(f"{r.kind}/{r.metadata.name}" for r in every if not r.ready),
    )


@pytest.fixture(scope="module")
def declaration() -> Declaration:
    """The estate's own grants, parsed with the catalog's model."""
    rendered = json.loads(kubectl("get", f"configmap/{RELEASE}-catalog-declaration", "-o", "json"))
    return Declaration.model_validate_json(rendered["data"]["declaration.json"])


@pytest.fixture(scope="module")
def admin() -> Identity:
    """The estate admin, who reads every project, warehouse and tuple."""
    return Identity.person(ADMIN_USER)


def test_every_declared_tenant_is_ready_and_stands_managed_by_git_with_its_grants(tenants: Tenants, declaration: Declaration, admin: Identity) -> None:
    assert tenants.projects and tenants.warehouses, f"the release {RELEASE}'s namespace declares no project or no warehouse, so nothing here is read"
    projects = {p.spec.id: ok(admin.http.get(f"{CATALOG}/management/v1/projects/{p.spec.id}", timeout=60)).get("managed_by") for p in tenants.projects}
    warehouses = {w.spec.id: ok(admin.http.get(f"{CATALOG}/management/v1/warehouses/{w.spec.id}", timeout=60)).get("managed_by") for w in tenants.warehouses}
    wanted = tenants.tuples() | declaration.tuples(root=ESTATE_ROOT, estate_warehouse=ESTATE_WAREHOUSE)
    held = {obj: tuples_on(admin, obj) for obj in sorted({grant.object for grant in wanted})}
    missing = sorted(f"{grant.user} {grant.relation} {grant.object}" for grant in wanted if (grant.user, grant.relation) not in held[grant.object])
    policies = {p.spec.id: ok(admin.http.post(f"{CATALOG}/management/v1/project/{p.spec.id}/policy/describe", timeout=60)) for p in tenants.projects}
    managed = {w.spec.id: ok(admin.http.post(f"{CATALOG}/management/v1/warehouse/{w.spec.id}/managed-access/describe", timeout=60)) for w in tenants.warehouses}

    assert (tenants.not_ready, projects, warehouses, missing) == (
        [],
        dict.fromkeys((p.spec.id for p in tenants.projects), "git"),
        dict.fromkeys((w.spec.id for w in tenants.warehouses), "git"),
        [],
    )
    assert {project: (kept.get("retention_days"), kept["cleanup_enabled"]) if kept["set"] else None for project, kept in policies.items()} == {
        p.spec.id: (p.spec.maintenancePolicy.retentionDays, p.spec.maintenancePolicy.cleanupEnabled) if p.spec.maintenancePolicy else None
        for p in tenants.projects
    }
    assert {warehouse: kept["managed_access"] for warehouse, kept in managed.items()} == {w.spec.id: w.spec.managedAccess for w in tenants.warehouses}
