"""A scratch tenant on the live estate, and the two Dex users a live drill plays its parts with.

The estate admin creates a project, a warehouse with its own bucket and a namespace in it, owns what it seeds there,
and grants the job identity the relations a drill names on that namespace. The job is never an owner. Everything is
deleted again at the end: the warehouse with its bucket and every table in it, then the project (`tenants.end`).
"""

from collections.abc import Iterator, Sequence

import tenants
from byo_scenario import ADMIN_USER, CATALOG, PIPELINE_USER, Identity, end_tenant, ok


class Tenant:
    """The scratch tenant one run drives, and what it must take down again."""

    def __init__(self, purpose: str, grants: Sequence[str]) -> None:
        """A tenant named for ``purpose``, one of :data:`tenants.INTENTS`."""
        self.admin = Identity.person(ADMIN_USER)
        self.job = Identity.person(PIPELINE_USER)
        self.project = tenants.stamped(purpose)
        #: The tenant's namespace, in its own warehouse (whose id is the project's), so no other tenant's names meet it.
        self.namespace = f"{self.project}$raw"
        self.grants = tuple(grants)
        #: Every table the run made in the tenant, all in its warehouse, whose end takes them.
        self.tables: list[str] = []

    def create(self) -> None:
        """Make the tenant at the catalog's doors: its project, its warehouse and then :meth:`furnish`."""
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
        """End the tenant: its warehouse with its bucket and every table in it, then the project (:func:`end_tenant`);
        what failed."""
        return end_tenant(self.project)


def provisioned(purpose: str, grants: Sequence[str]) -> Iterator[Tenant]:
    """A created tenant for a module fixture to yield, taken down afterwards whatever the drill did; a remnant fails."""
    made = Tenant(purpose, grants)
    try:
        made.create()
        yield made
    finally:
        left = made.tear_down()
        assert not left, f"the scratch tenant {made.project} was not fully removed: {left}"


def tuples_on(identity: Identity, obj: str) -> list[tuple[str, str]]:
    """Every tuple the store holds on ``obj``, as ``(user, relation)`` in order, as ``identity`` reads them through the
    catalog's tuple door, page by page: a reading a refused call must leave the same."""
    found: list[tuple[str, str]] = []
    params = {"object": obj}
    while True:
        page = ok(identity.http.get(f"{CATALOG}/management/v1/access/tuples", params=params, timeout=60))
        found += [(str(held["user"]), str(held["relation"])) for held in page["tuples"]]
        if not page.get("continuation"):
            return sorted(found)
        params["continuation"] = str(page["continuation"])
