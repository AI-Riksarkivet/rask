# 0236. The console lives inside a project (2026-12-10)

**Status:** accepted; supersedes [ADR 0202](0202-the-console-has-one-navigation-and-filters-by-project-in-the-url.md)'s
estate-wide lists and project filter. Source: the owner, 2026-12-10, through the question tool, after a live walk of
the console at helm revision 230: "should the layout really be home and project? Are you not inside a project if you see
tables warehouse and the rest.. the frontend is weirdly designed and does not make any sense at all". Answers: "Inside a
project", "Both? On each object make sense like lakekeeper" (authorization), "Runs on Versions + lineage" (provenance).

## Context

Measured 2026-12-10 on the deployed console (`web-console:e844db23e`), signed in as `alice`:

- **Nothing says which project a page belongs to.** The sidebar offers Home and Projects, then estate-wide Warehouses,
  Namespaces and Tables, each a flat list across every project with a project column and a `?project=` filter (ADR
  0202). A warehouse belongs to exactly one project and every namespace and table to one warehouse (ADR 0206), so the
  estate-wide lists show a hierarchy as if it were flat, and the project is a filter on a page rather than the place the
  reader is in.
- **A project's people are nowhere.** The catalog serves a project's members and roles
  (`/management/v1/projects/{id}/members`, `/roles`, `/roles/{role_id}/assignees`), which the rask operator declares as
  `LakehouseRole` resources (ADR 0235); no console page reads them.
- **Authorization is out of sight.** A table's and a namespace's Access tab opens on a collapsed "Access review" and a
  "Show authorization graph" button, so the tab shows nothing until clicked; a warehouse and a project have a grant list
  and no way to ask why someone holds a rung; the estate's Users & roles page draws every tuple of the estate at once.
- **Provenance is out of sight.** The catalog keeps each commit's run and inputs (ADR 0231) and serves them per version
  (`GET /management/v1/table/{id}/provenance`); the console reads only the lineage edges.
- **References.** A reference catalog's console is scoped by project: every catalog page is under a project, with a
  project switcher, and permissions are a tab on each object listing every grant at the level it is held (its own
  relation editor is switched off ahead of removal; it has no "why" view and no graph). It hides an action whose answer is
  a definite no, from per-object allowed actions and one batch check for a list's rows, and asks for a typed name before
  every delete. Its API is scoped by project too; the catalog's doors
  here are estate-wide by grant, so the console scopes what it shows by the project in its URL, which every id already
  carries (a namespace or table id opens with its warehouse, ADR 0206; a warehouse names its project).

## Decision

- **The project is in the URL, and every catalog page is under it.** `/projects/<project>` is the project's Overview;
  `/projects/<project>/warehouses/<warehouse>`, `/projects/<project>/namespaces/<namespace>` and
  `/projects/<project>/tables/<table>` are its objects, each id as the catalog names it. A page whose object does not
  belong to the project in its URL redirects to the project it does belong to, so a pasted or stale link lands right.
  What lies in the estate's own warehouse, which no project owns, is under `/estate/{warehouses,namespaces,tables}/…`.
  Those pages carry no estate-admin guard: the catalog authorizes each read, so a reader it grants an object there
  opens its page, and a reader it refuses is told there is no such object they can see. Only the sidebar's row for
  that warehouse is an estate admin's.
  The `/catalog/**` routes, the estate-wide Warehouses, Namespaces and Tables lists, the project filter and the
  `?project=` parameter are deleted, with no redirect (the estate is pre-production).
- **Which project is open is the URL alone.** Nothing about it is stored in a cookie or browser storage. `/` is Home for
  every reader (see the amendment below) and lists the projects the reader can reach; it says which listing failed and
  why with a retry when one did not, and tells a reader "No project yet" only when every listing answered and none
  places them in one.
- **One answer for the projects a reader can reach**, read by `/`, the picker and the switcher alike: those
  `GET /management/v1/projects` answers (memberships, or all to an estate observer), the memberships `/management/v1/me`
  names, and the project of every warehouse `GET /management/v1/warehouses` lists for the reader, which is how a reader
  holding a grant inside a project without membership reaches it. A listing that failed is said, never read as empty.
- **The project picker** (`/projects`) lists those projects. A reader `can_create_project` admits creates one there.
- **The sidebar is the open project's.** At its top a project switcher (the picker as a menu); under it the project's
  Overview, Warehouses (each warehouse a row, opening into its namespaces and tables as a tree the reader expands),
  Access and Activity. The picker has no row: the switcher's "All projects" opens it for every reader. Workbench stays at the
  foot. An estate admin sees a separate **Estate** group: Users & roles, Events, and the estate's own warehouse
  (`lance_catalog`, which no project owns); anyone else sees its rows disabled with the reason. A write that changes
  what the tree or the Overview lists re-reads that listing in its own flight.
- **Breadcrumbs start at the project**: project › warehouse › namespace(s) › table, each linking to its page.
- **The project's Overview** shows its warehouses (each with its namespaces and table counts), its labels and policies,
  and the latest commits to its tables from the commit feed. **Activity** is the project's commits in full, and, for a
  reader the catalog lets read the governance events, the project's governance changes.
- **Access is a tab on every object, open by default** — project, warehouse, namespace, table — answering, with no
  click, who holds which rung on it, **each grant listed at the level it is held**: the object's own `access/list` and
  each ancestor's (namespace, warehouse, project), every row naming where the grant comes from. Under it, for a person or
  role the reader picks, whether they hold an action and **why**: the path through roles and parents that grants it
  (`access/check` and `access/graph`, one hop expanded at a time). A warehouse and a project gain the `access/check` and
  `access/graph` doors a table and a namespace already have, each under the bar its own listing clears (a warehouse's and
  a project's `can_read_assignments`). A person or role is chosen from the project's members and roles, or pasted as an
  id, never typed as a free-form tuple. Grant and revoke stay where the reader may use them.
- **The project's people have a page**: **Members** (`/projects/{id}/members`) and **Roles** (`/projects/{id}/roles`, each
  role's assignees and the rungs it holds), and for one person "what they hold in this project", read from the project's
  objects' listings.
- **Every write is offered only to who may make it.** Each object page reads the caller's verdicts once
  (`access/my-permissions`) and disables, with the reason, every write the catalog would refuse; a verdict that could not
  be read leaves the control live and the refusal is shown in place. A list's row actions take the verdicts of the rows
  on screen in one request, which needs a batch check door on the catalog (one request naming up to a page's objects and
  actions, each answered as `my-permissions` would).
- **An object's lifecycle is on its own page**, in a Settings menu: rename where the catalog has the door, deletion
  protection (the `protection` doors, unused until now), deactivate and activate for a warehouse, drop or delete, and
  undrop where the object is in the trash. Every delete asks for the object's name typed out. The lists keep no
  lifecycle buttons.
- **A project is searched, not browsed only**: a search box over the project's namespaces and tables (the listings the
  reader is already answered), since the estate-wide lists that were the way to find a table by name are gone.
- **A reader who can see no project** lands on a page saying so, with their principal id to copy and send to whoever
  administers the project, rather than an empty picker.
- **The estate's Users & roles graph stays, and starts from one node**: the reader names a person, role or object (or
  takes "me"), the graph draws that node and its first hop, and each node expands on demand. The whole-estate drawing
  goes.
- **Provenance is shown where a version is**: the Versions tab shows each version's run (author, job, run id, time) and
  inputs, each input linked to its table at the version read; a Lineage edge opens the run that declared it.

## Consequences

- The four facts: **GitOps** — unchanged; the console reads what the catalog converges from git and marks it "Declared
  in git". **Cloud native** — unchanged; one static app behind the platform's Gateway. **Lance-namespace-idiomatic** —
  objects are still reached through the namespace doors by the ids the catalog names. **Zero trust** — the project in
  the URL is a view, not a boundary: every read is still the catalog's answer within the reader's grants, and a project
  the reader cannot see is said the same way as one that does not exist.
- The signer of a version's commit is not shown: the catalog keeps the event id with the run (`rask.provenance.event_id`)
  and not its signature, and a commit's announcement is signed by the catalog on its author's behalf, which the author
  field already names.
- The Playwright suite's routes move with the pages; its specs of the estate-wide lists and the project filter are
  deleted with them.

## Amendment (2026-12-13): `/` is Home for every reader

Source: the owner, 2026-12-13, deciding #901 (FE-026): "/" always shows Home. #901 gives Home its own content, the
product's wordmark, a "needs attention" summary (maintenance due or failed, trash about to expire, refused events) and
the reader's recent tables, and a Home the console skips for every reader holding one project is a Home most readers
never see. So `/` opens no project on its own: it is Home for every reader, with the projects the reader can reach
listed on it. A reader with one project reaches it from Home's list or from the sidebar's project switcher, one press
either way. Nothing else in this ADR changes: which project is open is still the URL alone, and nothing about it is
kept in the browser.
