# 0236. The console lives inside a project (2026-12-10)

**Status:** accepted; supersedes ADR 0202 (one navigation, with estate-wide lists filtered by project).

## Context

A warehouse belongs to exactly one project, and every namespace and table to one warehouse
([ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)).
Estate-wide lists show that hierarchy as if it were flat, and make the project a filter on a page rather than the place the reader is
in. Who holds access, a project's members, and the run and inputs of a version were each hidden behind a button or shown nowhere.
Owner: "should the layout really be home and project? Are you not inside a project if you see tables warehouse and the rest".

## Decision

- **The project is in the URL, and every catalog page is under it**: `/projects/<project>` and, beneath it, `warehouses/<id>`,
  `namespaces/<id>` and `tables/<id>`. A page whose object belongs to another project redirects there. What lies in the estate's own
  warehouse, which no project owns, is under `/estate/…`, where the catalog authorizes each read as anywhere else.
- **Which project is open is the URL alone.** Nothing about it is stored in the browser.
- **`/` is Home for every reader**, with the projects the reader can reach. It opens no project on its own, since most readers hold one
  project and would never see Home.
- **One answer for the projects a reader can reach**: those the projects door lists, the memberships `me` names, and the project of
  every warehouse the reader is listed, which is how a grant inside a project reaches a reader who is no member. A listing that failed
  is said, never read as empty. A reader who reaches none is shown their principal id to send to an administrator.
- **The sidebar is the open project's**: a project switcher, then its Overview, its warehouses as a tree, Access and Activity. An
  estate admin has a separate Estate group, which anyone else sees disabled with the reason.
- **Breadcrumbs start at the project.**
- **Access is a tab on every object, open by default**, listing each grant at the level it is held. Under it, for a person or role the
  reader picks, whether they hold an action and why: the path through roles and parents that grants it. A person or role is chosen or
  pasted as an id, never typed as a tuple.
- **A project's members and roles have pages.**
- **Every write is offered only to who may make it.** A write the catalog would refuse is disabled with the reason. A verdict that could
  not be read leaves the control live, and the refusal is shown in place.
- **An object's lifecycle is on its own page**, and every delete asks for the object's name typed out.
- **A project is searched** over the namespaces and tables the reader is listed.
- **The estate's authorization graph starts from one node** and expands on demand.
- **Provenance is shown where a version is**: its run and its inputs, each input linked to its table at the version read.

## Consequences

- The project in the URL is a view, not a boundary. Every read is still the catalog's answer within the reader's grants, and a project
  the reader cannot see is said the same way as one that does not exist.
- The signer of a version's commit is not shown. The catalog signs the announcement on its author's behalf, and the author is shown.
