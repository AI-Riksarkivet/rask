---
name: rask-frontend
description: The console — rask's one SvelteKit 3 + Svelte 5 single-page app in `frontend/` with no backend of its own: its route tree (the console lives inside a project) and its one navigation (the sidebar, the project switcher and the warehouse tree), browser sign-in (OIDC + PKCE against Dex, tokens in memory, `/config.json`, the CSP `serve.ts` sends), the browser data layer (`reads.svelte.ts`, `*.api.ts`, the bearer provider, same-origin `/api/*` per service), the bell (the reader's own activity log), the `/workbench` dock (`@ui-kit/core/dock`), and the gates (oxlint/oxfmt, svelte-check, vitest, the Playwright suite behind `e2e/edge.ts` and a mock issuer). Use when touching any `.svelte` or `frontend/` file, `#lib/api`, `#lib/flow` or `#lib/dock`; when adding a route, a page, a read or write, or a frontend dependency; when wiring nav or a guard; when building a dock or panel; when the bell lists a write wrongly or not at all; or when sign-in loops, a call 401s/404s from the browser, the CSP blocks something, or a frontend gate fails.
---

# rask frontend — the console

Every JS/TS file lives under `frontend/`, its own bun 1.4.4 workspace root (`package.json`, `bun.lock`, `knip.json`,
`.oxlintrc.json`, `.oxfmtrc.json`, `patches/`, `assets/`). Invoke everything scoped: `bun --cwd=frontend run <task>`.
The `--cwd=` form matters — `bun --cwd <path>` with a space silently no-ops. There is no Turborepo: the root scripts
are plain bun (`bun run --filter '*' <task>` or explicit sequences), so a task over a package runs only if that
package declares the script.

The workspace has **one member**, the console (`workspaces = ["console"]`, ADR 0223). Its design system is
`@ui-kit/core`, a dependency from the `ui` repository pinned to a full commit sha in
`console/package.json`; its `exports` name its `src/`, so the console compiles it from source and nothing builds
first. A component is changed in that repository and reaches the console by moving the pin, never by a patch here. Code
with one consumer lives in that consumer: the console's shell is `#lib/shell`, its API client `#lib/api`, its graph
views `#lib/flow`, its workbench's panels and named views `#lib/dock`.

Styling and component authoring live in **`rask-styling`**. Svelte 5 and SvelteKit idioms live in `svelte-skills:*`
and the `svelte` MCP. This skill is the plane above them: the app, its data, its sign-in, its gates.

The console is **the lakehouse's own UI** (ADR 0193): it reaches the catalog only through the public doors
any client uses, and the **product chart** ships it (`chart/templates/console.yaml`, `console.enabled`): the Deployment
and Service `rask-console` (image `web-console`, port `console.port` 3000), the ServiceAccount `rask-sa-console` with no
token mounted (the console calls no door as itself), the ConfigMap `rask-console-config` holding `/config.json`, and the
HTTPRoute `rask-console` sending `/` to it. `serve.ts` answers `/readyz`, the chart's readiness probe (it depends on
nothing but the files it read at start, so serving is being ready), and on SIGTERM stops accepting, answers the
requests in flight and exits 0. `make k3s-up` installs it with the lakehouse. The no-client lint
(`scripts/lakehouse_names_no_client.py`) scopes `frontend/` too, so no file here names a client.

## The one app

`frontend/console` (package `console`) is a SvelteKit app built with `@sveltejs/adapter-static` and
`fallback: 'index.html'`; the root `+layout.ts` sets `ssr = false` and `prerender = false`. Nothing renders on a
server, so browser globals are fine anywhere, and there is no `+server.ts`, `+page.server.ts`, `hooks.server.ts` or
`server` directory — adding one is adding a backend, which the owner ruled out ("SPA, no backend", 2026-11-04).

**SvelteKit 3's config and filename rules.** The project config is the `sveltekit({...})` call in
`console/vite.config.ts` (adapter-static, the CSP, `compilerOptions.experimental.async`); a `svelte.config.js` in the
console is a build error. `#lib/*` is a Node subpath import declared in the console's `package.json` `imports` and
written with the file's extension (`#lib/doors.ts`, `#lib/reads.svelte.ts`, `#lib/data/LabelChips.svelte`), as
`sv migrate sveltekit-3` writes it and `$app/tsconfig`'s `allowImportingTsExtensions` allows. Kit 3 reads a file named
`remote.*` (`/[/.]remote\.[^/]+$/`) as a remote-functions module, which is a build error without
`experimental.remoteFunctions`, and any `server` directory or `*.server.*` / `server.*` file as server-only
(`src/exports/vite/utils.js`); a directory named `remote` does not match, so the `remote/` folders of `*.api.ts`
modules are fine, and the data layer is `reads.svelte.ts`. `tsconfig.json` extends `$app/tsconfig`, which
`svelte-kit sync` writes into `node_modules/$app/`.

| path | what it is |
|---|---|
| `/` | Home for every reader (`+page.svelte`, ADR 0236): the wordmark, what needs the reader's attention (maintenance due or failed, trash about to expire, refused events, which link to the Events page's list; `#lib/home/NeedsAttention.svelte`: only points that need something or could not be read, else one line), the tables the newest commits changed that are still there (`recent-tables.svelte.ts`), and the projects the reader can reach, each with its tables counted, once every listing answered (pending while they are out, a failed one with its reason and a retry, "No project yet" with the principal key to copy and "Check again"). It opens no project on its own: one project is reached from Home's list or the switcher |
| `/projects` | the project picker (the gallery: the reachable projects, create gated on `can_create_project`, delete), opened by every reader from the switcher's "All projects"; it has no sidebar row |
| `/projects/[project]` | the project's Overview: who runs it, a bar per namespace that holds tables (`#lib/data/table-places.ts`, at most 12 counts), its latest changes; labels, maintenance, protection and the delete are in its Settings (`#lib/ProjectSettings.svelte`) |
| `/projects/[project]/{warehouses,namespaces,tables}` | the project's own lists (`WarehouseRegistry`, `NamespaceRegistry`, `TableRegistry`), each with one filled button in the page's head that makes one more, and no other write. The route group `(lists)` holds what the three share, so it stays in place from one to the next: the heading with that button (`headActions`, `#lib/list/list-head.svelte.ts`), the title and the tab strip. A route id carries the group (`/projects/[project]/(lists)/tables`), an address does not |
| `/projects/[project]/{members,roles}` | the project's members (`#lib/people/ProjectMembers.svelte`: add, change rung, remove through the members door) and roles (`ProjectRoles.svelte`: a closed role says who is in it, `RoleLine.svelte`, and `?role=<id>` opens one, `roleHref`; `RoleCreateDialog.svelte`; describe and delete inside the open role; `RolePeople.svelte`: who owns a role and who is in it, each since when), each write gated on the batch self-view, which answers nothing about a role: a security admin of the project (`can_read_assignments`) has every control, and whoever the role's own read names as an owner fills it and nothing else |
| `/projects/[project]/{access,activity}` | who can reach the project (`#lib/access/ObjectAccess.svelte`), and what happened in it (`#lib/changes/ProjectActivity.svelte`): one list of its writes and, for an estate admin, its governance changes |
| `/projects/[project]/{warehouses/[warehouse],namespaces/[namespace],tables/[table]}` | a catalog object's page under its project (`#lib/pages/WarehousePage.svelte`, `NamespacePage.svelte`, `#lib/data/TableDetail.svelte`). A table's page reads first (tabs `overview`, `preview`, `versions`, `lineage`, `connect`, `access`), and one that is only declared has Overview, Connect and Access. A warehouse and a namespace have those three too. Every write on the object is behind its one Settings menu (`TableSettings`, `NamespaceSettings`, `WarehouseSettings`) |
| `/estate/{warehouses/[warehouse],namespaces/[namespace],tables/[table]}` | the same pages for what lies in the estate's own warehouse, which no project owns; no client guard (the catalog authorizes each read: a reader granted an object there opens it, one it refuses gets "No <kind> <name> that you can see"); only the sidebar's row for the warehouse is an estate admin's |
| `/settings/access` | Users & roles, estate-admin only (`settings/+layout.ts`; `/settings` itself is no page, and its crumb is the Estate group's plain text), two tabs. The first is what one person or account holds, by a grant of their own or through a role (`#lib/access/PersonAccess.svelte` over `fetchHeld`; `?person=<key>`, without it the reader), and one button, confirmed by typing the name, that takes all of their own away through `DELETE /management/v1/access/principals/{principal}` (`offboardPrincipal`). `?tab=explorer` is the explorer (`#lib/access/Explorer.svelte`): three questions (can they, and why; who can; what can they do it to), each kept whole in the address (`question.ts`) and answered from the tuple store in sentences with the path drawn (`answer.api.ts`), above the graph of the grants around one node (`GrantGraph.svelte`, `?from=`, the reader without it), which each node opened adds to by its own first hop (`fetchHop`). The store is never read whole |
| `/admin`, `/admin/events` | the estate's Events, estate-admin only (`admin/+layout.ts`): the events the bus refused, each as a sentence with its reason, when it was refused, "Send again" and "Remove", which asks first (`#lib/admin/RefusedEvents.svelte`), above the live governance changes (`#lib/changes/EstateEvents.svelte`) |
| `/workbench` | one table's rows, versions and lineage in the dock, the table in `?table=` |
| `/auth/{login,callback}` | the sign-in round trip, client pages. The root layout draws them without the shell, since every load passes them before anyone is signed in |

There is no base path (the `sveltekit()` options set no `paths.base`), and SvelteKit soft-navigates every in-app link. Every `href` and
`goto` still goes through `resolve()` from `$app/paths`, which fills a route id's parameters: oxlint's
`svelte/no-navigation-without-resolve` is an error (`frontend/.oxlintrc.json`), and the two `-without-base` rules are off
because they flag `resolve()` itself (`frontend/TOOLING.md`). A path that carries a catalog name or id is written in the
route-id form, `resolve('/projects/[project]/namespaces/[namespace]', { project, namespace: encodeURIComponent(ns) })`
(`#lib/scope.ts` builds every catalog object's and project page's href this way; `#lib/Link.svelte` renders one as an
anchor, the lint's reason stated once there): kit 3 reads any string that
starts with `/` as a route id, and a name interpolated into one is split into segments with one shaped like a route
group dropped, so a namespace named `(staging)` would link to the list page
(`e2e/admin/tables-registry.spec.ts` pins it). A pathname
with a query is written without the leading `/`, ``resolve(`auth/login?redirect=${…}`)``, and `goto` takes kit 3's options
(`replace`, `reset: false`, `refreshAll`) and rejects a URL that names no route. The shell renders the root paths of the
nav config it is handed, so the rule is off under `console/src/lib/shell/**`; its root paths are what `resolve()` gives
in the console.

**Desktop only** (the owner's ruling): a page is designed, tested and photographed at desktop widths, 1280 px and up. Below its
breakpoint the shell's menu becomes the design system's own sheet, which is all a narrow window gets.

**One name per page.** A page opens with `#lib/PageHead.svelte` (its icon, `h1`, state and actions, and a line on what it is
for); a table's and a namespace's open with their path (`#lib/data/ObjectHead.svelte`). Each kind of thing has one icon wherever
it is drawn (`#lib/kind-icons.ts`). A page's sidebar row, breadcrumb crumb, `h1` and `<title>` say the same name (`#lib/nav.ts`'s
`PAGE_NAMES` feeds the crumbs outside a project, `GROUP_NAMES` the plain crumbs of `/admin`, `/estate` and `/settings`, "Estate";
`/` has the one crumb "No project yet"), and a longer description is the subtitle under the `h1`. A project's Overview
is the exception the sidebar forces: its row says "Overview" while its crumb, `h1` and title name the project. Every `<title>` is that name
followed by ` · rask` (`Events · rask`). A catalog object is named by its PATH, never by its `$` identifier
(`#lib/catalog-trail.ts`, ADR 0210): `catalogPath('acme$bronze$t')` is `acme › bronze › t`, which is its `h1`
(`#lib/data/ObjectHead.svelte`), its title before its collection (`acme › bronze › t · tables · rask`), while a child listed on its parent's page shows
its own segment, and a list cell says its thing once: the Tables list's table column is the table's own name beside a
namespace column holding the path, and the Namespaces list's namespace column is the path inside the warehouse beside
a warehouse column (search and sort still read the full id). The `$` id appears only where it
is something to copy: beneath the `h1` with a `CopyButton` (`@ui-kit/core/copy-button`), in the connect snippets, and in a
door's URL. A catalog object's breadcrumb is its path too: the root layout passes `catalogTrail(route.id, params)` as
`AppShell`'s `trail`, so a table's crumbs are project › warehouse › namespace(s) › table, each ancestor linking to its
page under the project (a project's Access and Activity are project › Access, project › Activity; what lies in the
estate's own warehouse opens with a plain "Estate"), and every other route's crumbs are its URL's. An error page has its own: `+error.svelte` sets
`<title>` and one `h1` from the error's `title` (`App.Error`; `requireEstateAdmin` gives "You don’t have access to
<area>") or the status in words, with the code small beneath. An address no other route matches is
`routes/[...missing]`, a 404 that names the address and links home; without that route the sign-in's `goto` back to such
an address would reject, and a completed sign-in look failed. The breadcrumb is the only trail: a detail page draws
no second one. A 403 on one object's read is the catalog keeping existence to itself, so its page says "No <kind>
<name> that you can see: it does not exist, or you hold no grant on it", never that the reader lacks access, and
describes nothing of it (no count, no tabs); a 404 reads the same, so the wording never tells a missing object from a
hidden one. The workbench names itself with a visually hidden `h1` (the dock is what it draws), and a list drawn in a
workbench panel heads itself with an `h2`, visually hidden where the tab above says the same (`frame="panel"`). A page says things in plain words, never in the terms only
the catalog's own code uses ("rung", "door", "registry record", "links to follow").

**A catalog object's page is under the project that holds it** (ADR 0236). The project is the one the object's
warehouse record names (every id opens with its warehouse, ADR 0206), so `#lib/pages/ScopeCheck.svelte` reads
`GET /management/v1/warehouses/{id}` and, when it names another project than the URL (or none: the root listing names
the warehouse and the registry holds no record, the estate's own), replaces the address with the object's page where it
is, keeping the query; a warehouse the reader cannot read leaves the page where it is. A link into another project is
therefore built under the current one and lands right. `/catalog/**` is gone with no redirect.

**The tabs of an object's page.** A table has Overview, Preview, Versions, Lineage, Connect and
Access; a namespace, a warehouse and a table that is only declared have Overview, Connect and Access; a project has its Access page.

**Under a table's name, on every tab, one sentence says when it was last written** (`#lib/data/LastWritten.svelte`): by
whom, with which job and from which tables, each at the version that was read. It is the provenance door asked without
`version`, which answers the last commit that changed rows or columns, so an index build or a compaction is no write.

**The Versions tab is a list with the chosen version beside it** (`TableVersions.svelte`, `VersionList.svelte`,
`VersionPanel.svelte`; the choice is the address's `?version=` and `?branch=`). The list is the history door's
(`fetchTableLog`, `GET /management/v1/table/{id}/history`, 50 a page), and `#lib/data/commit-words.ts` puts each row into
words: what it did, from the catalog's own name for the operation (`recorded_operation`), else from Lance's, and how many
rows it added or removed. The panel says who wrote it, what it was made from (`MadeFrom.svelte` over
`fetchVersionProvenance`) and what it changed, keeps Lance's own fields behind a fold, and holds the tag and the restore. A
version that the list does not hold (on a branch, older than the pages read, or removed by a clean-up) gets the panel too,
which says which of these it is. Beneath the list stand the tags and branches as Lance has them, no tag name treated
specially, and the deleted branches that the catalog still keeps (`TableRefs.svelte`, ADR 0229).

**Lineage opens with a sentence and one step** (`#lib/data/TableLineage.svelte`, ADR 0231). The `upstream` and the
`downstream` door are each read once, as deep as the catalog goes, and the reader picks one step, two or all. `lineageOf`
(`#lib/data/lineage.ts`) makes one graph of the two answers, in which a job stands once between what it read and what it
wrote, and `LineageCanvas.svelte` draws it from left to right, or from the top down where that is too wide to read. A table
reached only through one that the reader may not see (`via_hidden`) is joined by a dashed arrow, "via a table not shown",
and nothing else of the hidden one is drawn. `complete: false` is said in words, and an empty answer in one of three ways:
no write is recorded, the job of the last one did not name the tables it read, or that write named no job either.

**A drop says until when it can be restored, and offers the way back.** Before it, `KeptFor.svelte` says how long the
warehouse keeps what is dropped (`AfterADrop.svelte`, from the warehouse's `effective_delete_profile`; for a branch, the
`grace_days` of `branches/deleted/list`). After it, `sayDropped` (`#lib/data/restore-dropped.ts`) reads the object's own
trash entry for the exact deadline and puts Undo in the toast. Later the object's address shows `Dropped.svelte` in place of
its page, and a warehouse's and a namespace's page list their trash (`Trash.svelte`). A table or a namespace comes back
through `restore(entry)` alone, sent with the entry's `uuid`, because a name may have been dropped more than once. The
console's word is "Restore"; "undrop" is only the door's name.

**A table's Maintenance card and its Old versions panel tell what rask does from what it leaves to the reader's own job.**
The card (`#lib/data/table-detail/TableHealth.svelte`) says for how long versions are kept (`keptInWords`,
`#lib/policies.ts`), what the last run did and removed, and which compaction or index update is due, which the lakehouse
never makes itself (ADR 0162). `OldVersions.svelte` sets the table's policy. `RemoveVersions.svelte` removes versions at
once: it names those that would go, asks for the table's name, and deletes exactly the ones it named (the spec's
`version/delete`), because the maintenance door would judge anew what goes.

**Access is one row per person**, on all four (`#lib/access/ObjectAccess.svelte`, mounted afresh for each object): what each can
do, from see to give access, and through what. An open row says why in a sentence, draws the path and takes back a grant made on
the object itself, after a question that says what they keep. `fetchReach` (`reach.api.ts`) needs two sources, and each answers
half:

- **What a person can do** is the object's own `access/list`: OpenFGA's ListUsers over every `can_*`, the holders after
  inheritance with roles expanded. It says nothing of why, and read as a list of grants it would name people who hold nothing here.
  Seeing a project, warehouse or namespace is marked `also_held_beneath` there: whoever has a grant on something inside sees it
  too and is not listed, which one sentence under the list says (`insideWords`).
- **Through what** is read off the stored tuples: each level's `access/graph` (the object, its namespaces, its warehouse, and
  its project from `GET /management/v1/warehouses/{id}`) and the members of every role they name. `ways.ts` turns them into reasons
  by repeating what `model.fga` lets each relation give and what flows down, so **a change to `model.fga` is a change to `ways.ts`
  and `ways.test.ts`**. A person whom the list names and no grant explains keeps the row, which says so. The sentences are in
  `way-words.ts`, tested beside it, and never say more than the reads tell: what the reader may not see is named as a gap.

`fetchReach` asks the reader's rights on the object and on everything above it first, in one request, and sends only the reads
those allow.

A level or a role the reader may not read is a line above the list ("Not visible to you: …"), never read as nobody. The page
calls a level by its noun (`rungNoun`) and a right by what it lets a person do (`way-words.ts`). The stored relation names and the
catalog's own actions stand behind one fold (`#lib/Fold.svelte`), `StoredGrants.svelte`. The grants made on what is inside a
warehouse or a namespace have a fold of their own, "Access to what is in it" (`GrantsInside.svelte`: a dropped object's among them,
taken back with the entry's `?uuid=`). `GiveAccess.svelte` offers the levels of `rungs.ts` that
the object's `my-permissions` lets the reader give. A refused write is worded by `notDone` (`levels.ts`). A grant's `since` is a
day with the whole moment in its title (`Since.svelte`), as on every list of direct grants.

**A person is picked, never typed as a tuple**, in the console's ONE person picker (`#lib/people/PrincipalField.svelte`): the
project's roles and members as the catalog names them (`#lib/remote/people.api.ts`), the principal directory
(`principals/search`) where the page says the reader may grant, and whatever is typed offered as itself ("Use …"), so a pasted key
always works; a refused members or roles read says why in one line.

**What else an object's page holds.** A table's Overview shows its data contract (`#lib/data/TableContract.svelte`, ADR
0212), read from `POST /management/v1/table/{id}/contract/describe` (`fetchTableContract`, `#lib/data/contract.ts`): the
ODCS document's id, version and status, who set it and when, and its columns (a nested one by its dotted path, its physical
type, required, primary key), or one line saying the table holds none and that a modifier or an owner of it sets one at the
`contract/set` door; the console writes no contract, and a refused read is one line. Both Overviews hold the object's labels
(`#lib/data/ObjectLabels.svelte`, ADR 0211): its chips, each a button that opens who set the label and when
(`LabelChip.svelte`, on every list that shows labels), and, for whoever the catalog lets label it, an add form offering the
`available` definitions its own `labels/describe` answers, so an owner who is no member of the project can label. A
project's page defines its labels and, for who holds `can_administer`, renames them (`ProjectLabels.svelte`; the objects
keep a renamed label); the Tables and Namespaces lists carry a labels column and a label filter (`label-filter.ts`) fed by `labels/objects`
of the list's own project, or of every project the reader sees in the workbench's panel (`label-index.svelte.ts`). Nothing in
the console reads a tier: a namespace's layer, where a project wants one, is a label it defines. Connect (`#lib/data/ConnectSnippets.svelte` over `#lib/data/connect.ts`) gives a pylance and a
LanceDB snippet that reach a table, a namespace or a warehouse through the catalog's Lance REST namespace
(`lance_namespace.connect("rest", {"uri": <origin>/api/catalog, "headers.Authorization": ...})`), with the bearer read from
`RASK_TOKEN` and the storage credential the catalog vends on each open; it names the issuer and the audience scope from
`/config.json` (`auth.issuer`, `auth.scopes`) and holds no secret. A table with a classified column gets one snippet
instead (`rowsSnippet`), which reads the rows through `CountTableRows` and `QueryTable`: the catalog vends nobody a
credential for it (ADR 0148), so code that opens its files fails. The page judges that on main's schema, as `describe`
answers it; a column classified only on a branch does not show there. The Copy token button puts the reader's own access
token on the clipboard and nowhere else (never the page, storage, or the bell: it is no `command`), and the page says that
it carries all their rights and when it ends. Run a changed snippet as written against a real catalog before it ships.

**One navigation, the sidebar, on every page** (ADR 0236). At its top a project switcher
(`#lib/sidebar/ProjectSwitcher.svelte`, the shell's `sidebarHeader`): the open project, and the projects the reader
reaches to move to, each a link, and "All projects". The reachable projects are ONE answer, `readReachable(me)` in
`#lib/projects.ts` (the projects listing, which names every project that holds something the reader may see, and their
memberships), which `/`, the picker (`galleryOf`) and the switcher all read: a listing still out is
`pending`, and one that failed is in `failed` with its reason in words (`failedInWords`) and said where the list is
shown, with a retry, never read as empty. A reader who is no member of the project (`seesAsMember`, `#lib/catalog.ts`) opens it
all the same, and its Overview says that they see only what they were given (ADR 0240). Which project is open is the URL alone (`page.params.project`): nothing is kept in a
cookie or storage. `consoleSidebar(me, project, …)` in `#lib/nav.ts` builds the rows: with a project open (none for one that answers 403 or 404), its Overview,
Warehouses, Members, Roles, Access and Activity;
then an Estate group (Users & roles, Events, and a row for each warehouse the root listing names
and the registry does not, the estate's own, `/estate/warehouses/<id>`, while something lies in it); and Workbench pinned at the foot. The console's shell
(`#lib/shell`) renders it (`app-sidebar`, `page-nav`) inside one `<nav aria-label="Pages">`, the switcher above it. The
top bar holds only the sidebar's toggle, the breadcrumb (the route's own path, `pathCrumbs`, named and linked by
`AppShell`'s `pages`; a group such as Estate is plain text), Jump to a table (`#lib/search/TablePalette.svelte`, the
design system's command palette through `AppShell`'s `headerActions`, also on ⌘K / Ctrl+K: it searches the catalog's
`GET /management/v1/tables?q=` once typing settles and each row is a link to the table's page under the open project, and more than 20 matches are said),
the bell and the account menu. A row the caller may not
open (the Estate rows for anyone but an estate admin) renders DISABLED
with a plain-words reason ("Only estate admins can open this.", or the sign-in reason when `me` is unresolved), printed
once under its group and set as each row's `aria-describedby`, so a keyboard reaches it too (the icon rail's
tooltip carries it as well), and drops its children, so a disabled row hands out no link. A group the reader closed holds
their choice, and marks its heading while it holds the current page.

**The warehouse tree stands in a column between the menu and the page** (ADR 0236), on every page `inCatalog(routeId)`
(`#lib/catalog-trail.ts`) names: the three lists and each warehouse's, namespace's and table's page, the estate's own
included. The tree is `#lib/sidebar/WarehouseTree.svelte` on the design system's `FileTree`: the project's warehouses from
its record (on an `/estate` page, the one warehouse the page lies in), each opening into its namespaces and a namespace into
its own namespaces and tables. A level is read when it opens, and not again because another row or the open project changed.
Each row is a link to its object's page (an ARIA treeitem: arrows move and open, the chevron opens without following). The
row of the page on screen is selected and brought into view; the levels above it open by themselves, and so does a lone
warehouse. A row's id is its kind and catalog id (`#lib/sidebar/tree.ts`). What is open is kept in the root layout, so it
survives a page without the tree: arriving at an object's page opens the levels above its row, and they stay open on the
pages after it until the reader closes them (`afterNavigate`). A write that changes what a level lists re-reads it in its
own flight: `tablesChanged`, `namespacesChanged` and `warehousesChanged` in the commands' modules call
`read.refreshIfRead(args)` (`#lib/reads.svelte.ts`), which re-reads the instance those arguments name only if something read
it, so a level nobody opened costs nothing.

The column is the shell's (`AppShell`'s `pane`, `#lib/shell/side-pane.svelte`), its width and whether it is open are kept in
`localStorage` (`side-pane-state.svelte.ts`), and the page beside it is never mounted again when either changes. That is why it is
not the design system's `ResizableSplit`, which has no hidden state and keeps a share of the room, so the column would change
width with the window. A window too small for the width the reader set draws the column narrower and keeps the width. Below 1440
px the menu shows icons while the column is open, until the reader opens the menu themselves. Where the menu is a sheet there is
no column: a project's tree stands beneath its Warehouses row (the row's `below` snippet), inside its `li`, and the estate's own
pages have none.

**A project's page draws what it holds through `#lib/pages/ProjectGate.svelte`**, which reads the project and hands it to its
children. A later read that gets no answer changes nothing on the page, since it may hold what the reader has typed; only a 403 or
a 404 takes the children away.

**Every list is made of the same parts** (`#lib/list`): `ListView` keeps the search, the sort, the page and each filter's picks
in the address (`?q=`, `?sort=`, `?page=`, `?label=`), replaced and not pushed, so a link and Back bring the list back
(in memory in the workbench, whose panels share one address); `listTable` drives core's `DataTable` from it, 25 rows a page;
`ListBar` holds the search, the filters and the count ("3 of 13 tables"); `FilterMenu` is every filter behind one button, with a
chip for each pick (two picks of one filter widen it, two filters narrow each other); `fadeEdges` fades the side a wide table goes on
past. A click on a row opens the object's page, and no row has a write. `TablesTable.svelte` is the table of tables, on the
Tables list and on a namespace's Overview.

**Settings is one menu at the right of a page's head** (`#lib/settings/SettingsMenu.svelte`): each item opens a side panel, the one
that takes something away stands last and apart, an item the reader may not use is not offered, and without one there is no button. A form
in a panel calls `formInPanel({ typed, busy })` (`open-forms.ts`), and the panel then asks "Leave without saving?" before it closes on
something typed and stays while a write is out. A table's, a namespace's and a warehouse's protection is one switch
(`ProtectedSwitch.svelte` over `ProtectionOf`), and what is protected cannot be dropped or deleted until its name is typed to clear it.

**A project's lists are its own.** The Warehouses, Namespaces and Tables pages (`WarehouseRegistry`,
`NamespaceRegistry`, `TableRegistry`, each given `project`, the last two its `warehouses` from the project's record) show
this project's rows. Every namespace and table id begins with its warehouse (ADR 0206), so a project's tables are those
of its warehouses, one read each (`fetchTables({ warehouse })`, joined by `joinTables`, `#lib/data/warehouse-lists.ts`).
A table whose own protection is on is marked Protected (`protected` in the listing; its namespace's or warehouse's protection is not told there). The workbench's Tables panel (`TableRegistry project={null}`) lists the first 100 tables the reader may see, each with
its project beside it (`projectOf` over `ProjectIndexRead`) and a link that puts it on the bench, says when there may be more, and sends
its search text and label to the catalog. There is no project filter and no `?project=`.

**The Preview tab's choice is the address's** (`#lib/data/TablePreview.svelte`, `preview-choice.ts`): `?version=` and
`?branch=`, shared with the Versions tab, and one `?column=` per chosen column, absent for the latest version and for every
column. A tag is offered beside the version and branch it names. The catalog's query door reads main alone and answers 406
for a branch, and 403 for a column the reader may not see; both are shown in its words with the pickers kept. The rows are
always read at a version by its number, the newest one's too, because a row's files are asked for later, by its place in
that version (`#lib/data/cells/cell-file.svelte.ts`): a blob column's from the blobs door, up to 2 MiB of each as its cell
comes on the screen, and the rest once it is opened (above 50 MiB once the reader asks, and of one the page cannot show
once it is saved); a plain binary column's out of the answer itself.

**A file from a table is what its first bytes say** (`cells/file-kind.ts`), and any other is handed to the browser as
`application/octet-stream`: an SVG or an HTML document opened from an object URL runs with the console's origin and its
signed-in reader, and the name and MIME columns beside it are written by whoever may write the table.

**A cell's value is printed to its last digit** (`cells/value-text.ts`), from Arrow's own integers: `String()` of what
apache-arrow answers rounds a nanosecond timestamp and shows a decimal as its 32-bit words.

**The Namespaces page reads and writes through the catalog's own doors** (`NamespaceRegistry.svelte`,
`warehouse-lists.ts`). It lists each of the project's warehouses (`GET /v1/namespace/<warehouse>/list`), one request per
warehouse, and takes the nested namespaces and the counts from the warehouses' tables, a table counted for every
namespace above it (`namespacesAbove`, `#lib/api/identifiers.ts`); a
warehouse whose listing failed (a deactivated one answers 403) is named with why, never folded into "no namespaces".
Its create makes a namespace directly under a warehouse with the spec's CreateNamespace on `<warehouse>$<name>`
(`createWarehouseNamespace` in `warehouses.api.ts`). There is no warehouse-binding door.

**A project or warehouse git declares shows "Declared in git"** (`#lib/data/DeclaredInGit.svelte`, `declaredInGit`
reading `managed_by === 'git'` on the read, [[XC-213]]): the catalog refuses its lifecycle doors (deactivate, activate,
protection, delete) with 403, so a declared warehouse's page has no Settings, and
the project page keeps a declared project's delete on screen but disabled, with `DECLARED_IN_GIT_REASON` as its
description, rather than offer what will be refused.

**Every page in the sidebar works** (ADR 0210). A view that needs what no Gateway route serves a browser (the platform's
telemetry store for an audit trail, the NATS monitor for streams, a stores-by-class registry no door keeps) has no page:
a page that can only say it cannot work is not offered. The e2e mocks serve only doors that exist, and answer no more
than the catalog does: an unseeded `contract/describe` answers `contract: null` (`e2e/mock-contracts.ts`), as for a table
holding none, and a table's `describe` holds its schema and version only where the request asks for
`load_detailed_metadata` (`e2e/admin/mock-catalog.ts`).

## Sign-in and tokens

`#lib/auth.svelte.ts`, on `oidc-client-ts`: OpenID Connect authorization code with PKCE, as a PUBLIC client
(`console.oidc.clientId`, `rask-console` by default, which holds no secret). The dev Dex declares it as the lakehouse's
own, under its own `console` value (`deploy/fixtures/dex/chart/values.yaml`), with redirects to
`http://localhost:8080/auth/callback` and `http://localhost:5173/auth/callback`, apart from the `clients` seam so no
client's values can drop it; a platform's issuer registers the same public client. The dev Dex enforces PKCE
for every authorization code (`oauth2.pkce.enforce: true`, `codeChallengeMethodsSupported: [S256]`,
`deploy/fixtures/dex/chart/templates/dex.yaml`), and its own `rask-web` client is confidential with no redirect, signed in
as by the live lanes' password grant, so no browser signs in through it. Tokens live **in memory only** (`InMemoryWebStorage` user store); only the
transient PKCE state rides `sessionStorage` for one redirect. A reload therefore starts signed out and goes back to the
issuer, and one that keeps a session (the dev Dex does) answers at once. The root `+layout.ts` sends a signed-out visit to the
issuer and returns to the requested path; the `/auth/*` pages are the round trip.

**The session is renewed without leaving the page** ([[FE-021]]). The console's scopes carry `offline_access`
(`console.oidc.scopes`), so the issuer grants a refresh token, kept in memory like the others. `renew()`
(`auth.svelte.ts`) exchanges it (`signinSilent`, the refresh-token grant, never an iframe: the console forbids
framing itself) a minute before the access token expires and when a door answers 401: `#lib/api/client.ts`'s `send`,
the one way a request leaves the browser, asks for one renewal and sends the request again, a write included, since a
401 means the door did nothing. Callers during an exchange share it, so a burst of 401s spends one refresh token.
A GET or a HEAD the network dropped is asked again once, `/config.json` too (`askAgainIfDropped`): Chromium drops every
connection it is opening when an interface of the machine gains or loses an address (a VPN, a container). A session that cannot be renewed (no refresh token, or the issuer refuses it) has ENDED once a door refused its token or
it expired: `auth.ended`, and the root layout shows a notice with "Sign in again", floating above every layer and announced once; an open modal also gets a copy first in its own flow (`#lib/session/into-open-modal.ts`), since its focus scope keeps the keyboard from the page. Nothing redirects on a timer, so
what a person typed is never thrown away. The mock issuer takes its behaviour per spec by cookie (`issuerBehaviour`
in `e2e/admin/session.ts`: the token's lifetime, an authorize error, the renewed token, a refused refresh).

**Signing out is an act, not a page.** The account menu's Sign out calls the `onsignout` the root layout hands the
shell (forget the activity log, then `logout()`). There is no `/auth/logout` route, so no link a person is sent to
signs them out. `logout()` calls
`signoutRedirect()` while the user is still held, so the end-session request carries `id_token_hint`; `signoutRedirect`
removes the user itself before it navigates. Without an `end_session_endpoint` it removes the user and goes to
`/auth/login?prompt=login`, so an issuer that keeps a session authenticates whoever signs in next instead of reusing it.
Dex v2.46.1 keeps sessions, reads `prompt` (`server/authflow/login.go`) and advertises its end-session endpoint
(`server/discovery/discovery.go`) only with its sessions flag on, `DEX_SESSIONS_ENABLED`, which the dev fixture sets
([[XC-223]]), so the dev Dex ends its session at sign-out.

**The issuer, client and scopes come from `/config.json`** (`{issuer, clientId, scopes}`, validated with valibot),
which the product chart renders from its values (`rask-console-config`: `auth.oidc.issuer`, `console.oidc.clientId`,
`console.oidc.scopes`), so the built app carries no environment. `issuer` may be absolute or a
same-origin path. Sign-in is OFF only where the config says so, `{"signIn": false}` (no bearer is sent; the auth-off
Playwright project serves `e2e/console-config.off.json`). A missing, malformed or unreachable `/config.json` fails
closed: `auth.svelte.ts` sets `configError`, and the root `+layout.ts` answers 503 saying why, with no `/api` call.

**The scopes are load-bearing.** The lakehouse's governed doors refuse a token whose `aud` does not name the
lakehouse, which Dex grants through `audience:server:client_id:<audience>`, and, where `auth.oidc.connectors` names a
Dex's connectors (the dev estate's), one without `federated:id` (`lakehouse.governed.idp_identity`: "a client asks for
the federated:id scope"). The chart adds the audience scope to `console.oidc.scopes` itself (`auth.oidc.audienceScope`,
or built from `auth.oidc.audience`), and `federated:id` only under that connector map, so no value can drop them; with `auth.enabled=false` it renders `{"signIn": false}`.

**The CSP travels with the app.** The `csp` option of `sveltekit()` in `vite.config.ts` declares it (mode `hash`: `default-src 'self'`,
`script-src 'self'` plus the bootstrap hash, `connect-src 'self'`, `style-src 'self' 'unsafe-inline'` for Svelte's and
Bits UI's inline styles, and `blob:` in `img-src` and `media-src` for the files the page fetched itself). `serve.ts` lifts that policy out of the built `index.html`, removes the meta tag, and sends it
as a HEADER, adding the configured issuer's origin to `connect-src` and `frame-ancestors 'none'`, plus
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Strict-Transport-Security` for its own host (read only over https)
and `Cross-Origin-Opener-Policy: same-origin` (the workbench's popouts are same-origin and keep their opener). Each file goes out as the
`.br` or `.gz` the build wrote beside it (adapter-static's `precompress`) where `Accept-Encoding` takes one, with `Vary`;
`index.html` is compressed at start, after the meta tag is lifted out, so its on-disk copies are never sent. The meta tag must go: a meta policy and a header
policy both apply, so a meta `connect-src 'self'` would block a cross-origin issuer whatever the header said. A library
that compiles code at runtime is blocked by `script-src`: `patches/apache-arrow@21.2.0.patch` replaces apache-arrow's
`new Function` null check with a closure that keeps upstream's semantics (held to upstream's compiled function by
`console/src/lib/arrow-null-values.test.ts`; the one divergence is in `frontend/TOOLING.md`), without which the
insert-rows and create-with-rows forms break.

**A client guard is disclosure, not authorization.** `admin/+layout.ts` and `settings/+layout.ts` refuse a non-admin
in the browser, and a person can bypass them. What authorizes is the catalog's own check on every request
(FGA, estate-admin on the root); the guards keep the UI from offering what will be refused.

## Fetching data

The browser calls every API itself, **same-origin**, with the signed-in person's bearer; the platform's Gateway routes
each prefix to its service (`rask-services-fleet`). `#lib/upstreams.ts` is the one table of bases, the same bytes on
every estate:

| base | service | what the browser sends |
|---|---|---|
| `/api/catalog` | the catalog | its own paths below the prefix (`/api/catalog/management/v1/me`, `/api/catalog/management/v1/commit-events?…`, `/api/catalog/v1/table/{id}/query`); the catalog strips the prefix itself (`rask.catalogPublicPrefix`) |

**The bearer is attached in one place.** `#lib/api/client.ts` takes a provider the app installs once
(`setBearerProvider`, called by `auth.svelte.ts`), and `upstreamJSON` / `requestJSON` send it on every call;
`#lib/doors.ts::catalogJSON` is the catalog's door over it. The result is the shared `ApiResult` union: 0 unreachable, n
answered-n with the upstream's `{detail}`, 502 contract drift (a payload that fails its valibot schema).

**A schema that mirrors a generated model is declared through `mirrors`** (`#lib/api/mirrors.ts`):
`mirrors<components['schemas']['WarehouseResponse']>()(v.object({…}))` returns the schema unchanged and fails the type
check at that line when the schema outputs a field or a type the model does not declare, or refuses a value (absence
included) the model allows, so a `make openapi` that changes a model fails `bun --cwd=frontend run check`. A mirror may
leave out fields it does not read. A field the console types on purpose (an open string where the model has an enum, a
defaulted field the door always sends) is named in the second type argument, `mirrors<Model, 'field'>()`, with a
comment saying why; a named field that matches the model is an error too. A schema with no generated model (the
console's config, stored state, a form's own draft, an ODCS document) is not declared through it.

**A read gives up, a write is waited for** ([[LH-577]]). `upstreamJSON` gives a GET or HEAD the poll's 8 s
(`FETCH_TIMEOUT_MS`) and a write none of its own; `requestBytes`, the Arrow row writes, waits `WRITE_TIMEOUT_MS` (120 s) and
sends the write's `Idempotency-Key`. Each row-writing form holds a `WriteKey` (`#lib/data/write-key.svelte.ts`): one key per
batch, kept while an unanswered (0), conflicting (409) or failed (5xx) write of the same rows is retried, so the catalog
applies it once, and a new one once the write is settled or the rows change; the form's button reads "Try again" while one
is held.

**A failure is said in the place of what is missing.** A page, a list or a tree level that could not be read says why and
offers "Try again" (`#lib/ReadFailed.svelte`, its reason from `failedInWords`), so it is never taken for an empty one. What
got no answer is also asked for again by itself, at growing intervals (`#lib/ask-again.ts`); what was refused is not. A
write is worded by `writeFailed` (`#lib/write-failed.ts`) from what the caller knows: the act, who may do it, what may have
happened, and what to say where the name is taken. A write that got no answer (0) or a 5xx may have landed, so it is NOT
CONFIRMED, in the page and in the bell, and never "not applied". A sentence with a name, a link or a time in it is a list of
pieces (`#lib/sentence.ts`) drawn by `#lib/Sentence.svelte`.

**A read that gets no answer leaves the page as it was.** No answer is a status of 0, 401, 429 or 5xx, or a throw. Once a
read has been answered, such a one changes neither `.current` nor `.error`, because "could not be read" in the page's place
would take away what the reader typed, or the dialog that says how a write went. The root layout says that the page may be
out of date and reads again by itself, at growing intervals (`#lib/OutOfDate.svelte`), until the read is answered. So
`.current` is a failure only while nothing has been read. A page shows `.current` itself, never a last good answer or an
awaited copy of its own, which would not follow the next answer. A read made of several requests holds their failures in its
value (`Reach.failed`), or one that got no answer passes for an answer. What may act only on what was read now, such as an
editor whose save writes every row, holds `read().visit()` and waits for an answer of that visit.

**One declaration per door.** A door is read by one `query` in one module, and every page that needs it imports that
one (tables are `fetchTables({ warehouse, namespace, label, q, enough })` in `#lib/data/remote/catalog.api.ts`, over
`GET /management/v1/tables`): a second declaration is a second cache, which a write's refresh does not reach. A reader of
every warehouse gives `enough` and says so when `more` comes back, since the estate's tables have no bound.
`tablesChanged(id)` re-reads each list on which `id` can stand. The e2e mocks answer three tuples and look at twenty tables
a page (`e2e/mock-tables.ts`), so a reader that stops at a first or an empty page fails its spec.

**`#lib/reads.svelte.ts` is the data layer**: `query` (a cached, refreshable read), `query.live` (a cursor that advances),
and `command` (a write), in the browser. Every `*.api.ts` module (`#lib/remote/`, `#lib/data/remote/`, `#lib/admin/remote/`,
`#lib/live/`, `#lib/storage/remote/`) declares its reads and writes with them. A component holds a read in one `$derived`
and its `.current` in another, since a derived does not track the state of a read that it created itself, and holds a live
cursor as `live().current` and `live().error`: a live cursor is no promise, because a template `await` of one held the
page's render batch open until its first value, and Svelte 5.57.3 read state written in that batch as its old value
elsewhere (the sidebar's groups stayed `hidden` on a hard load of `/admin/events`). A `command` is declared with its label
first, `command(label, schema, run)`: a string or a function of the caller's input, naming the action and its object for the
activity log (below). Calling a read with the same arguments returns the SAME instance, so a write's
`read.refreshIfRead(args)` updates every holder. That is why a page shows `.current` and never a copy of an answer: a write
can come from elsewhere, such as the Undo of a drop made on the page before, and the copy would stay as it was. A read
settled within 1 s is reused (a burst deduplicates). A generation fence lets only the latest start write a read's state: a
refresh started while an older read is in flight supersedes it, so the older answer, however late, never overwrites the
newer one or clears `loading` early. The instance caches stay unbounded on purpose, because "same arguments, same instance"
is what a write's refresh relies on. Input is validated against the function's valibot schema, defaults applied, so a
command's body carries its schema's defaults.

**The bell is the reader's own activity log** (`#lib/activity.svelte.ts`, ADR 0193), as Lakekeeper's console keeps its
notifications. Every `command` records its outcome: a success, an `ApiResult` failure with its status and `detail`, or
a thrown error (a schema refusal included), which is recorded and re-thrown. Reads record nothing: a read's failure
renders on its own page. The log lives in `sessionStorage` under the signed-in principal, in memory when storage is
unavailable (every access in try/catch), at most 100 entries and none older than 24 h, and `activity.forget()` clears
it at sign-out. Not `localStorage`: the next person on the same browser profile would find it. Nothing in it is read
from or sent to a service. The bell and its list are the design system's `@ui-kit/core/activity-center`, which the root layout puts in the
shell's `headerActions`; `bellEntry` gives it each entry with its outcome and our words for it: 0 and a 5xx are "Not
confirmed", and a success is its mark alone, with "Succeeded" for a screen reader.

**A principal is shown by its name, with its key behind a copy control** (`#lib/access/identity`'s `Subject`, used
wherever the console shows one, the bell included through its `about` snippet). A stored subject is first
read as its principal key (`#lib/access/principal.ts`'s `principalKey`: `user:` dropped and the id percent-decoded, a
userset as written), the form every access door takes back and what the copy control writes. A machine's name is read off
its key with no lookup (`kubernetes~system:serviceaccount:<ns>:<name>` is `<name>`, `<idp>-client~<client>` is
`<client>`; `#lib/access/principal-names.ts`); a person's is what the catalog's `POST /management/v1/principals/names`
answers the reader, every key a page renders batched into calls of at most 100, each key asked once and held for the
page's life (`#lib/remote/principal-names.svelte.ts`); a person without a display name is shown by their email, and one with
neither, a failed call and anything that is no key by the key. A name authorizes nothing. A list that scans by row (the events feed) passes `truncate`, one line cut with an
ellipsis, the whole key in its title.

**A write control renders only where the reader may make it** (FE-025). A page asks the batch self-view
(`POST /management/v1/access/my-permissions`, at most 1000 pairs and 100 names a call, `#lib/access/my-permissions.ts`'s
`planCalls`) for the (relation, object) pairs it offers, through `#lib/remote/my-permissions.svelte.ts` (verdicts held for
the page's life, each pair asked once, and what a page's components ask in one moment sent together): one object's with
`const gates = gatesFor(() => ({ kind, id }), [...relations])`
while the component is set up, then `{#if gates.may(relation)}`; a list's visible rows with `judge([...])` from an effect
and `gateOf(object, relation)` per row. An unanswered verdict renders no control, and `#lib/OutOfDate.svelte` says so once
for the whole page and asks again; where authorization is off (406) every control is offered. A dropped object is asked
about by its `uuid`, because another object may have its name by now. **A read that the catalog refuses some readers waits for
its right too**, because the catalog records each refusal: `gates.read(relation, () => fetch…(…))` sends it to who holds the
right and answers 403 to anybody else, as the door would. A member, role or grant git declares
(`managed_by: git`, or listed by an object's `access/declared`) is marked with `DeclaredInGit` and offers no write.
A verdict tells the reader's rights and not the object's state: in a deactivated warehouse the catalog refuses every read
and write but a revoke, so a page reads that from the warehouse's record (`status`), offers no write there, and says so
in place of "No table … that you can see" (`#lib/pages/DeactivatedWarehouse.svelte`).
`e2e/admin/write-gates.spec.ts` holds the pages to this: a new write control joins its `PLACES` under the one relation
that decides it.

**A write that takes something away asks first, and says what stops working and what stays.** Access, a service or a policy
is asked about with `#lib/ConfirmWrite.svelte` (a warehouse's deactivation, a member, a grant, a maintenance policy): set
its `about` to what the question is about. Every delete waits for the name of what goes, typed (`@ui-kit/core/confirm-by-name`,
ADR 0236), and so do a deregister, clearing a protection, removing old versions, and a change to every row. A
warehouse's bucket is a choice of its own and waits for its own name as well. An option that overrides a refusal (a
warehouse's cascade) is offered only after that refusal. Restoring a version takes nothing away, so it is a plain
question.

**A dialog stays open while its write is out** (`unlessBusy`, `#lib/unless-busy.ts`), so that its answer is shown where the
question was asked. Read what the write is about before the first `await`: browser Back can put another object on the page
before the answer comes, so move the reader on only from the page they asked on (`onThisPage`, `#lib/this-page.ts`).

**A moment in a sentence, in a table's versions and in a trash list is `#lib/Moment.svelte`**: `22 Dec, 03:14` in the
reader's time zone, with the year where it is not this one, and the whole moment in its title. Under a heading that says
the day (Events, Activity) it is `<Moment at clock />`: `14:03`; the bell's times are the design system's, in the
browser's locale. The lists of tables, warehouses and commits print
it whole, `YYYY-MM-DD HH:mm:ss UTC+01:00` (`@ui-kit/core/utils`' `formatZoned`).

**What happened is one list, `#lib/changes/`**, on Events, a project's Activity and the Overview's newest five lines.
`change.ts` turns a governance event (`changeOf`) or a project's commit (`changeOfCommit`) into a `Change`. Its `WORDINGS`
is typed by the generated `ControlAction`, so a new action of the catalog fails `bun run check` until it has its words.
`settled` (`list.ts`) leaves out what only follows from another change in the list (a grant with a `reason`, the commit of a
create), and `linesOf` joins one person's repeats. `ChangeList.svelte` draws the chart, the filters (`?kind=`, `?q=`, `?at=`)
and the days. A project's writes come from `GET /management/v1/projects/{project}/commits`, page by page
(`project-changes.svelte.ts`).

**Liveness rides cursors, not timers.** `#lib/live/tick.svelte.ts` wraps the shared `commitFeed`/`controlFeed` streams
of `feeds.api.ts` as `commitTick`/`controlTick`, read through `liveRead` (`#lib/api/live.svelte.ts`), which opens on mount and
treats a cursor's arrival as no change. Data mutations move the commit cursor: `commitFeed` follows the catalog's commit feed forward from the stream's head
(`#lib/api/commit-feed.ts`'s `commitPulse`: the head is a read with no `since` and `limit=1`, each poll reads what lies
after the cursor, a visible commit or a `reset` is one pulse, a head of 0 is asked again and never followed, since
`since=0` reads from the stream's oldest message, and the value is a count of changes of its own, since a reset can hand
back the cursor it held). Home's recent tables and the workbench's Events panel read the newest 500 messages (`RECENT_WINDOW`, the
door's ceiling) and, when none is one the reader may see, say so. Governance mutations (grants, warehouses, tenants) move the control cursor. `controlFeed` is the page's ONE poller of `/management/v1/events`: it
keeps the recent window the events page renders as well as the generation the cursor reads. It parses the page envelope
strictly and each event alone (`readEvent`), so one malformed event is listed as unreadable and the cursor moves on;
a failed poll is yielded as `failure` (status and the catalog's `detail`; 0 unreachable, 502 drift) for the events
page to say, and the feed polls again, ending only on a 403. It polls only while the root layout's `me` is an estate admin (`isEstateAdmin`,
`#lib/estate-admin.ts`, the one rule): the catalog refuses everyone else (`can_observe_events` on the estate root), so
another reader's pages read on mount and after their own writes. A timer is right only when nothing publishes the change (a liveness probe)
or time itself is the change (a countdown).

## The workbench — `@ui-kit/core/dock`

`/workbench` draws its panels in the design system's `Dock` (ADR 0200, ADR 0223), over **horizon-layout** (pinned exactly in
the console's `package.json`, within the design system's peer range): the library closes, opens, maximizes, pops out and docks
back where a panel stood, and has keyboard control built in (the tab list takes arrows, Shift/Ctrl/Alt moves and splits; the
resizer is a focusable `separator`). Its tab list points at the active tab with `aria-activedescendant` and owns its tabs by
`aria-owns`, so the tabs are not the list's DOM descendants (`e2e/workbench/dock.spec.ts` reads the owned ids). The page
(`routes/workbench/+page.svelte`) binds one `Arranged`, names each panel, and passes `onfollow`, so that the page follows a link
clicked in a panel's own window. `#lib/dock` holds what is the console's: the panel ids and the first layout (`panels.ts`), what
the panels show (`panels/`), what they share (`bench.svelte.ts`), and the named views and their store.

Five panels: `RowsPanel`, `VersionsPanel` and `LineagePanel` draw the table page's own components for the table in `?table=`
(`TablePanel.svelte` reads it; `?version=` chosen in Versions is what Rows shows), and are the first layout; closed at first are
`EventsPanel` (the catalog's commit feed through the workbench's one `EventFeed`, `#lib/dock/bench.svelte.ts`, in the lines of a
project's Activity: `changeOfFeed`, `ChangeLine`) and `TablesPanel`
(the very registry a project's Tables page renders, the first tables of every project). A panel RENDERS THE PAGE'S COMPONENT: it
is not a smaller re-implementation. A new panel is an id in `PANEL_IDS` and its entry in the page's `PANELS`.

**Four invariants.** Break any and the dock is wrong:

1. **A panel holds nothing in component state that must survive a remount.** The library renders only the active tab
   of a group, and remounts a panel when it is moved, maximized or popped out. Data lives in a module
   (`bench.svelte.ts`) or a shared read instance (`TableRegistry` seeds from its reads' `.current`); scroll position,
   search text and sort order reset, and that is accepted. `e2e/workbench/dock.spec.ts` pins it with reads that stop
   answering.
2. **A panel reads no context.** A popout mounts the panel in another window, outside the page's component tree, with
   the page's stylesheets copied in; horizon-layout mirrors the page's `<html>` class, `data-theme` and inline custom
   properties onto that window, so the theme, mode and accent follow. A bits-ui overlay portals to the page's document unless the panel
   sets another: `TablePanel` gives a layer in its own window through `BitsConfig`. Bits UI gives the focus back in the
   page's own window alone, so an overlay whose focus must come back names its own `onCloseAutoFocus`.
3. **The arrangement is one value.** The page binds one `Arranged`; what is stored, or saved as a view, is `homeOf` of it, a
   popped-out panel docked where it stood. A stored layout is read with the library's `readStoredLayout` against `PANEL_IDS`.
   Its three outcomes are `ok` / `absent` / **`unreadable`**, which shows the default with a notice and refuses every
   save (the library's `LayoutAutosave`, `views.svelte.ts`) until the person presses Reset layout, so nothing is written over a layout
   that exists and could not be read. Where layouts and named views are kept is decided in `#lib/dock/store.ts` alone:
   this browser's `localStorage`, one key per person (`rask-workbench:` and the SHA-256 of the principal's id), holding
   the layout, the views and the last table's id and nothing else; memory where storage is refused, said in one line. Sign-out keeps them
   (a preference), unlike the activity log.
4. **The dock's stylesheets load with the app.** `app.css` imports `horizon-layout/horizon-layout.css` and the
   design system's `--hl-*` → token mapping (`@ui-kit/core/styles/horizon-layout.css`) under `layer(base)`, so a popout copies them when it opens. A dock's
   parent must be a SIZED flex item (`flex: 1 1 0`, `min-height: 0`), or the split has no height to divide.

## Develop

| loop | command | what runs |
|---|---|---|
| UI against the cluster | `make dev-k3s` | reuses :8080 when it already serves the issuer, else port-forwards `kube-system/traefik` 8080:80, waits for `/dex` and the catalog's `/api/catalog/management/v1/commit-events` (200 or its 401), runs `vite dev` (:5173) with `/api` proxied there, and stops the forward by PID |
| UI against an edge you name | `make dev` (`RASK_EDGE_URL`, default `http://localhost:8080`) | `vite dev` on :5173 |

`vite.config.ts` serves `/config.json` from `CONSOLE_CONFIG_FILE`, else the committed `frontend/console/dev/config.json`
(issuer `http://localhost:8080/dex`, client `rask-console`, the chart's scopes), so a dev server signs in against whichever
issuer that file names. Under `vite dev` SvelteKit sends that `csp` as a header (measured on kit 3.1.1), so the dev server widens `connect-src` by
exactly the issuer's origin, as `serve.ts` does for the image; the built app's own policy is untouched. The Vite origin
(:5173) is cross-origin to Dex on :8080, which answers CORS for it (the Dex fixture's `console.allowedOrigins`). The image is `.docker/frontend.dockerfile`
(`make console-image` → an OCI tarball named `web-console:<tag>`, through `dagger call image --name=frontend`): a builder stage builds
the app (with `@ui-kit/core`, fetched from GitHub at the commit `bun.lock` records, compiled from source), the runtime stage holds only `build/` and `serve.ts`, runs as uid 10001 under tini on :3000, and
fits a read-only root filesystem.

## Gates

| command | runs |
|---|---|
| `bun --cwd=frontend run build` | the app's `vite build`, compiling `@ui-kit/core` from source |
| `bun --cwd=frontend run check` | `svelte-check` in the console (three times: the app, `tsconfig.tools.json` for `serve.ts` and the e2e code, and `tsconfig.api.json`, which adds `exactOptionalPropertyTypes` to `src/lib/api`) |
| `bun --cwd=frontend run test` | vitest in the console (its `#lib/api` suites and the shell's breadcrumb included) |
| `bun --cwd=frontend run lint` / `fmt:check` | oxlint / rsvelte-fmt in the console |
| `bun --cwd=frontend run knip` | the whole JS graph at once (`knip.json`) |
| `bun --cwd=frontend run test:e2e` | the console's Playwright suite, which builds the app |
| `make frontend-check` | check, lint, fmt:check, test and knip |
| `bunx playwright test --config playwright.live.config.ts` in `frontend/console` | the console of an installed lakehouse, with nothing mocked (`e2e/live/`): two people of the development Dex sign in, and one shares a table with the other. `scripts/e2e_stack.sh` runs it at the end of its `lane` sessions |
| CI | `dagger call frontend` (check, test, lint, fmt:check, every one run and the job failing if any did), `web-e2e` (`test:e2e`) and `e2e-stack (lane)` |

Lint is **oxlint** (`svelte/require-each-key: error`, `svelte/no-reactive-reassign: error`,
`svelte/no-navigation-without-resolve: error`, via `@rsvelte/oxlint-plugin`);
format is **oxfmt** with tabs, single quotes, `printWidth: 100`. ESLint and Prettier are not installed.

**The Playwright suite runs the BUILT app** (`frontend/console/playwright.config.ts`) behind `e2e/edge.ts`, a Bun-native
stand-in for the Gateway: one origin that routes each `/api/*` prefix to a seed-driven mock upstream (`e2e/mock-*.ts`,
`e2e/*/mock-*.ts`) and everything else to the shipped `serve.ts`, so its CSP, compression and SPA fallback are what the
specs meet. Vite preview is not used: it crashes under Bun's `node:http` proxy, and the host has no Node. Three origins of
the one build, one per family of specs: **auth-off** (`e2e/*.spec.ts`, `e2e/catalog/`, `e2e/workbench/`, served
`e2e/console-config.off.json`, `{"signIn": false}`), **estate** (`e2e/projects/`, `e2e/settings/`, `e2e/activity/`,
`e2e/home/`) and **admin** (`e2e/admin/`). An auth-on origin serves `e2e/console-config.json`, naming `e2e/mock-oidc.ts`
under `/oidc`, so sign-in runs the app's real PKCE round trip: the mock issuer refuses, at `/auth`, any client but
`rask-console`, a `redirect_uri` other than the origin's `/auth/callback` and a request without an S256 challenge, and at
`/token` a verifier that does not match it, and serves an `end_session_endpoint` (omitted for a context carrying the
`mock_oidc_no_end_session` cookie, `withoutEndSession()` in `e2e/admin/session.ts`). Its session is the identity cookie, and
like an issuer that keeps one, it answers `prompt=login` with its login page even while it holds it. There is no test-only
bypass in the app. Ports are declared in `e2e/ports.ts` and `e2e/admin/ports.ts`. A spec takes a warehouse's record from
`e2e/warehouse.ts`, typed by the catalog's contract, so that a field the catalog adds is added in one place. A read the
browser makes can also be stubbed per spec with `page.route`, except in a spec that opens a popout: with a route on the
context, Playwright holds the stylesheet requests of a window opened as `about:blank`, and the window renders unstyled for a
reason the app does not have (measured 2026-11-11, Playwright 1.65). On a host that runs the cluster, a failure with
`net::ERR_NETWORK_CHANGED` in its trace (`--trace retain-on-failure`) is a pod that started or ended, and leaves a blank
page or a read that failed: `rask-rustfs-bucket-events` starts one every five minutes, on the minute.

**TypeScript.** `strict` and `noUncheckedIndexedAccess` are on in the app (`frontend/console/tsconfig.json`);
`exactOptionalPropertyTypes` stays off for an upstream reason in Svelte code (Bits UI "union too complex"), and is on for
the API client (`tsconfig.api.json`). The app's `tsconfig.json` extends `$app/tsconfig` and covers `src`; the console's `check` runs
`svelte-check` a second time with `tsconfig.tools.json`, which type-checks the code that runs under Bun and Playwright
rather than in the browser (`serve.ts`, `playwright.config.ts`, `e2e/**`, with `types: ["bun"]`). Validation is
**valibot**.

**`derived_inert`.** Svelte warns `Reading a derived belonging to a now-destroyed effect` when a closing (inert) subtree's
derived is read. bits-ui 2.18.1, the pinned version, raises it from its dismissible and escape layers, and
`patches/bits-ui@2.18.1.patch` stops it (`frontend/TOOLING.md` § The bits-ui patch). To locate such a warning in a browser, use CDP (`Runtime.consoleAPICalled`'s
`stackTrace`), not `page.on('console')`, which Vite's client re-wraps.

Run the Svelte autofixer on every `.svelte` file you touched (`svelte:svelte-code-writer`, or the `svelte` MCP when it
connects) until it reports clean.

## Staying on-stack

Animation → **GSAP** via `{@attach}`. Bar charts → `#lib/chart/BarChart.svelte`
(one series, on d3-scale). Graphs →
**Svelte Flow** via `#lib/flow` (`GraphCanvas`, its one mount, which also keeps a node reached with the keyboard in sight).
**dagre** places the access graphs and a table's lineage through `arrange` (`#lib/flow/arrange.ts`). Components → `@ui-kit/core`. Validation → **valibot**. Sign-in → **oidc-client-ts**. A
dependency that duplicates the stack is a no; extend the stack instead.

## Where to go deeper

- `rask-styling` — how the console uses `@ui-kit/core`: the stylesheet, tokens, the appearance.
- `rask-services-fleet` — the Gateway routes for `/api/*` and the services behind them.
- `rask-architecture` — workspace planes and membership.
- `docs/AUTHZ.md` — what the console's guards are and are not.
