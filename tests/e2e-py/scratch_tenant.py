"""A scratch tenant on the live estate, and the two Dex users a drill plays its parts with.

The estate's admin owns the tenant, and the job identity holds only the relations a drill names. All of it is deleted at
the end.
"""

from collections.abc import Iterator, Sequence

import tenants
from byo_scenario import ADMIN_USER, CATALOG, PIPELINE_USER, Identity, end_tenant, ok


class Tenant:
    """The scratch tenant one run drives, and what it must take down again."""

    def __init__(self, purpose: str, grants: Sequence[str]) -> None:
        """A tenant named for `purpose`, one of `tenants.INTENTS`."""
        self.admin = Identity.person(ADMIN_USER)
        self.job = Identity.person(PIPELINE_USER)
        self.project = tenants.stamped(purpose)
        #: The tenant's namespace, in its own warehouse, whose id is the project's.
        self.namespace = f"{self.project}$raw"
        self.grants = tuple(grants)

    def create(self) -> None:
        """Make the tenant at the catalog's doors: its project, its warehouse and then `furnish`."""
        tenants.record(self.project)
        ok(self.admin.http.post(f"{CATALOG}/management/v1/projects", json={"id": self.project}))
        ok(self.admin.http.post(f"{CATALOG}/management/v1/warehouses", json={"id": self.project, "project": self.project}))
        self.furnish()

    def furnish(self) -> None:
        """Make the tenant's namespace in its standing warehouse and grant the job its relations there."""
        admin = self.admin
        ok(admin.http.post(f"{CATALOG}/v1/namespace/{self.namespace}/create", json={}))
        for relation in self.grants:
            ok(admin.http.post(f"{CATALOG}/management/v1/namespace/{self.namespace}/access/grant", json={"user": self.job.principal, "relation": relation}))

    def tear_down(self) -> list[str]:
        """Delete the tenant's warehouse, with its bucket and tables, then its project, and answer what failed."""
        return end_tenant(self.project)


def provisioned(purpose: str, grants: Sequence[str]) -> Iterator[Tenant]:
    """A created tenant for a module fixture to yield, taken down afterwards; anything left behind fails the module."""
    made = Tenant(purpose, grants)
    try:
        made.create()
        yield made
    finally:
        left = made.tear_down()
        assert not left, f"the scratch tenant {made.project} was not fully removed: {left}"


def tuples_on(identity: Identity, obj: str) -> list[tuple[str, str]]:
    """Every tuple the store holds on `obj`, as sorted `(user, relation)`, read by `identity` at the catalog's door."""
    found: list[tuple[str, str]] = []
    params = {"object": obj}
    while True:
        page = ok(identity.http.get(f"{CATALOG}/management/v1/access/tuples", params=params, timeout=60))
        found += [(str(held["user"]), str(held["relation"])) for held in page["tuples"]]
        if not page.get("continuation"):
            return sorted(found)
        params["continuation"] = str(page["continuation"])
