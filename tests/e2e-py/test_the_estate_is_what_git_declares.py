"""The estate is what git declares: the rask operator converges the tenant resources, the catalog converges the
estate declaration, and the doors leave both be (ADR 0235).

Two declarations reach a deployed estate from git. The tenants are lakehouse resources (`rask.dev/v1alpha1`) applied
to the release's namespace (`deploy/tenants/`), which the operator reconciles through the catalog's doors as the
declaring identity. The estate's own grants (its administrator and the roles the release's services hold on its root)
are the ConfigMap `<release>-catalog-declaration` the catalog mounts and converges itself
(`chart/templates/catalog-declaration.yaml`), parsed here with the catalog's own model
(`catalog.services.declaration.Declaration`). Read back on the deployed estate with no call to a door that makes
anything:

- each resource in the release's namespace reads Ready; each project and warehouse they declare stands, its record
  marked `managed_by: git`; and each tuple they ask for (a project's admins, each grant) and each the estate declaration
  asks for is held on its object, read through the estate admin's tuple door;
- a door asked to change what git declares of a warehouse refuses: a deactivation answers 403 code 15 naming git, and
  the warehouse's record reads the same after it.

NOTHING HERE CHANGES A DECLARATION, because it is git's. A release whose namespace declares no warehouse fails the
refusal leg rather than skipping it, so a `--require-live` drive cannot pass without one.

Run via ``bash scripts/e2e_live.sh tests/e2e-py/test_the_estate_is_what_git_declares.py``.
"""

import json

import pytest
from byo_scenario import ADMIN_USER, CATALOG, DEX, Identity, ok
from chaos import RELEASE, kubectl
from lance_namespace import ErrorCode
from pydantic import BaseModel, ConfigDict
from refusals import assert_refused
from scratch_tenant import tuples_on

from catalog.services.declaration import Declaration, GrantTuple
from lakehouse.governed.fga_ids import user_object
from lakehouse.problems.envelope import PROBLEM_JSON


#: The estate root and the estate's own warehouse: the defaults of `RASK_FGA_ROOT_OBJECT` and
#: `RASK_FGA_DEFAULT_WAREHOUSE_OBJECT`, which no chart value changes.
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


class ProjectSpec(_Read):
    id: str
    admins: list[str] = []


class WarehouseSpec(_Read):
    id: str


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
    """The tenant resources the release's namespace holds, as `kubectl` reads them."""

    projects: list[Resource[ProjectSpec]]
    warehouses: list[Resource[WarehouseSpec]]
    roles: list[Resource[RoleSpec]]
    grants: list[Resource[GrantSpec]]
    not_ready: list[str]

    def tuples(self) -> set[GrantTuple]:
        """Each tuple the resources ask for: a project's admins, each role's members, and each grant to a principal or a
        role on a project or warehouse. A role is named by the id its resource's status reports."""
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
    """The tenant resources in the release's namespace, with every one not Ready named."""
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
    """The estate declaration the release renders for its catalog, as the catalog reads it."""
    rendered = json.loads(kubectl("get", f"configmap/{RELEASE}-catalog-declaration", "-o", "json"))
    return Declaration.model_validate_json(rendered["data"]["declaration.json"])


@pytest.fixture(scope="module")
def admin() -> Identity:
    """The estate admin, who reads every project, warehouse and tuple."""
    return Identity.person(ADMIN_USER)


def test_every_declared_tenant_is_ready_and_stands_managed_by_git_with_its_grants(tenants: Tenants, declaration: Declaration, admin: Identity) -> None:
    projects = {p.spec.id: ok(admin.http.get(f"{CATALOG}/management/v1/projects/{p.spec.id}", timeout=60)).get("managed_by") for p in tenants.projects}
    warehouses = {w.spec.id: ok(admin.http.get(f"{CATALOG}/management/v1/warehouses/{w.spec.id}", timeout=60)).get("managed_by") for w in tenants.warehouses}
    wanted = tenants.tuples() | declaration.tuples(root=ESTATE_ROOT, estate_warehouse=ESTATE_WAREHOUSE)
    held = {obj: tuples_on(admin, obj) for obj in sorted({grant.object for grant in wanted})}
    missing = sorted(f"{grant.user} {grant.relation} {grant.object}" for grant in wanted if (grant.user, grant.relation) not in held[grant.object])

    assert (tenants.not_ready, projects, warehouses, missing) == (
        [],
        dict.fromkeys((p.spec.id for p in tenants.projects), "git"),
        dict.fromkeys((w.spec.id for w in tenants.warehouses), "git"),
        [],
    )


def test_a_declared_warehouse_is_refused_a_deactivation_at_its_door(tenants: Tenants, admin: Identity) -> None:
    assert tenants.warehouses, f"the release {RELEASE}'s namespace declares no LakehouseWarehouse, so git's hold on one cannot be read"
    warehouse = tenants.warehouses[0].spec.id

    refused = assert_refused(
        lambda: admin.http.post(f"{CATALOG}/management/v1/warehouses/{warehouse}/deactivate", timeout=60),
        status=403,
        code=ErrorCode.PERMISSION_DENIED,
        unchanged=lambda: ok(admin.http.get(f"{CATALOG}/management/v1/warehouses/{warehouse}", timeout=60)),
        foreign=(),
    )

    assert (refused.headers["content-type"], refused.json()["detail"]) == (
        PROBLEM_JSON,
        f"warehouse:{warehouse} is declared in git, which owns its status, deletion protection, delete profile and existence. Change its "
        "declaration in git; a door admits only the identity that reconciles it.",
    )
