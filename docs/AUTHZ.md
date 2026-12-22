# Who can see and do what in the console

The console reads three identity facts from `GET /management/v1/me` (through its `#lib/api`), each derived from FGA by
the catalog:

| Fact                         | Type                       | Means                                                                 |
| ---------------------------- | -------------------------- | --------------------------------------------------------------------- |
| `estate_admin`               | `boolean`                  | `can_administer_estate` on the FGA root object: the estate owner.      |
| `can_create_project`         | `boolean`                  | The caller may create a project (ADR 0143).                            |
| `projects[].role`            | `'admin' \| 'member'`      | Per-project membership, one row per project the caller can see.        |

A lookup OpenFGA does not answer within the request's budget is answered as granting nothing (`false`, no project)
and named in `unanswered` (`estate_admin`, `can_create_project`, `admin_projects`, `member_projects`), so a page says
"could not be read" rather than "you belong to no project". The project listing marks the same gap on each project
whose `admins` it could not read (`admins_unanswered`).

The same answer carries two facts about the catalog rather than the caller: `catalog_version` and `read_only`
([API.md](API.md)).

The console invents no role of its own: anything finer (can this user drop THIS table, grant on THIS namespace) is an FGA
check the catalog makes, asked ahead of a control at `POST /management/v1/access/my-permissions` and again on the call
itself. The frontend never decides authorization: it decides **disclosure**.

## The three layers, and what each one is for

1. **Information architecture** — the sidebar, the console's one navigation, renders no link to a surface
   the identity cannot use: such a row is shown disabled with the denial's wording and hands out none of its
   children. `estate_admin` is the only fact it reads (`frontend/console/src/lib/nav.ts`). This is courtesy,
   not security.
2. **The route guard** — the console's `/admin` and `/settings` layouts read `/management/v1/me` in the browser and show a
   `403` page to a non-`estate_admin` before any admin component renders. Fail-closed on every ambiguity: no
   token, a 401/403, a timeout, an unreachable catalog, or a `/management/v1/me` response that drifted from the
   contract all land in the same branch as "not an admin". The console has no server of its own, so this guard runs
   in the browser and is **disclosure, not authorization**: a person who edits the page can render the admin views,
   and every call those views make is still refused by the catalog.
3. **The backend** — every read and write is a browser call to the catalog with the signed-in
   person's bearer, and each runs the real FGA check against that bearer. **This is the only layer that cannot be
   bypassed**, and it is the one that actually authorizes.

## What the console holds

The console is a single-page app with no backend of its own, as Lakekeeper's console is:

- **One credential, the person's own.** The browser signs in to the platform's issuer (Dex in development) with
  OIDC and PKCE on the lakehouse's own public client (`console.oidc.clientId`, `rask-console` by default; the
  development Dex declares it under its `console` value, `deploy/fixtures/dex/chart/values.yaml`) and attaches that person's access token to every call. The development Dex binds every authorization code to an S256
  challenge (`oauth2.pkce.enforce`), and its own sign-in client `rask-web` is confidential, with no redirect, so no
  browser signs in through it. There is no service credential anywhere in the console, so no anonymous or signed-out
  read reaches a door with anyone's authority.
- **Sign-out ends the issuer's session where the issuer offers it.** When discovery advertises an
  `end_session_endpoint`, the console redirects there with the held id token as `id_token_hint`, which also drops the
  user; otherwise it drops the user and sends the next sign-in with `prompt=login`, so an issuer that keeps a session
  authenticates the person again rather than reusing it (`logout` in `frontend/console/src/lib/auth.svelte.ts`). The
  dev Dex advertises no end-session endpoint and keeps no session: Dex v2.46.1 does both, and reads `prompt`, only
  with its sessions flag on (`DEX_SESSIONS_ENABLED`, off by default, unset in the fixture), so it shows its login form
  on every sign-in.
- **Tokens live in memory.** Nothing is written to `localStorage` or a cookie; only the transient PKCE state survives
  the sign-in redirect. A reload signs in again through the issuer: at once from an issuer that keeps a session,
  through the login form of the dev Dex, which keeps none. A strict Content Security Policy,
  set by the console's own server, limits where the page may load code from and connect to.
- **Same origin, no CORS.** The product chart's HTTPRoute `rask-console` sends `/` to the console's server on the
  platform's Gateway, beside the lakehouse's `/api/*` routes, so the page and the APIs share one origin.
- **The bell holds only the person's own writes.** Each write the console sends records its success or failure in an
  activity log kept in the tab's `sessionStorage` under the signed-in principal, at most 100 entries and none older than
  24 h, and cleared at sign-out. It is not `localStorage`, where the next person on the same browser profile would find
  it. Nothing in it comes from a server, so it discloses nothing the person's own calls did not answer (ADR 0193).
- **Signed-out page loads start the sign-in.** A call answered `401` exchanges the refresh token for a new access token;
  where that fails the session has ended, and the console says so over the page and offers the sign-in, so nobody is
  redirected away from a draft (`frontend/console/src/lib/auth.svelte.ts`).

## Per surface

| Surface               | Anonymous (auth on)      | Signed in, no estate_admin                                     | estate_admin                     |
| --------------------- | ------------------------ | -------------------------------------------------------------- | -------------------------------- |
| `/`, `/projects`      | Sent to sign in.         | Home (what needs attention, recent tables) and the project picker, one entry per project the caller reaches. | Same, plus every project.        |
| `/projects/{project}/…` | Sent to sign in.       | The project's warehouses, namespaces, tables, members, roles and access. Every read and write is FGA-checked per object by the catalog. `/estate/…` shows the same pages for the warehouse no project owns. | Same; FGA still decides per object. |
| `/admin/…`, `/settings/…` | Sent to sign in.     | **403 page from the route guard.** The nav entries are disabled; every estate-admin call is refused by the catalog. | Full access.                     |

## Known and deliberate

- **A destructive control renders only on the caller's own allowed verdict.** A page asks the catalog what the caller may
  do to the objects it shows (`POST /management/v1/access/my-permissions`), and drop, rename, deregister and protection
  render only where the answer allows them; a verdict that did not come offers none and says so
  (`frontend/console/src/lib/remote/my-permissions.svelte.ts`). The label controls render for every signed-in caller, and
  the catalog refuses the ones without `can_label`.
- **`projects[].role` drives display only.** The gallery and the projects list label a membership
  `admin` or `member`; nothing in the UI gates on it. Per-project authorization is FGA's, per request.
- **Auth-off stacks are fully open** by construction — no OIDC env means no identities, and the
  backend answers `estate_admin: true` for dev parity.

## What pins this

The console's Playwright suite (`frontend/console/e2e`) drives the admin guard: a member sees the `403` page on every
admin route, an admin passes, and a catalog outage fails closed. That the catalog refuses an admin call from a
non-admin bearer is pinned by the catalog's own suites, because that refusal is the one that authorizes.
