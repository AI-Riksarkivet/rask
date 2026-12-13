// A tiny in-memory stand-in for the catalog the lakehouse pages call, served at `/api/catalog` behind
// the e2e edge: `GET /management/v1/events` (the control-events feed's live poll), `GET /management/v1/me`
// (the admin area's door) and `/v1/table`. Test-control endpoints (`__mock/*`) seed responses, seed
// events, simulate a governance mutation and toggle 403. It serves only doors the catalog serves.
//
// EVERYTHING mutable is keyed by the BEARER, never by shared server state: the suite is fullyParallel,
// so a spec that flipped a shared "current identity" — or read a shared request log — would race every
// other spec. session.ts mints the token per browser CONTEXT (the access spec appends a per-test
// suffix), so each test carries its own identity and nothing is shared.

import { contractDoor } from '../mock-contracts';
import { labelDoor } from '../mock-labels';
import { ME_ADMIN, ME_MEMBER, TOKEN } from './session';
import { MOCK_CATALOG_PORT } from './ports';

type ControlEvent = {
	event_id: string;
	occurred_at: string;
	action: string;
	object_type: string;
	object_id: string;
	actor: string | null;
	extra: Record<string, unknown>;
	object_name?: string | null;
};

// Events and the 403 toggle are PER BEARER, like everything else mutable here. The bare `__mock/add`
// calls control-events.spec.ts makes (no bearer in the body) land in the TOKEN.admin bucket — the one
// its own signed-in server polls — so that file's serial discipline still holds within itself, while a
// spec that mints per-test bearers (access.spec.ts) can move ITS cursor without ever appearing in
// another file's feed. Before this split, the access live-update spec's `__mock/add` landed in the one
// global array and could make the console spec's "No recent changes." assertion flaky — or worse, pass
// it vacuously with a foreign event.
const eventsByBearer = new Map<string, ControlEvent[]>();
const modeByBearer = new Map<string, 'ok' | 'forbidden'>();
const eventsOf = (bearer: string): ControlEvent[] => {
	let list = eventsByBearer.get(bearer);
	if (!list) {
		list = [];
		eventsByBearer.set(bearer, list);
	}
	return list;
};

/** The identity behind each e2e bearer. Unknown/absent token → 401, exactly like the real catalog.
 *  PREFIX-matched: the access spec signs in as `e2e-token:admin:<testId>` so its per-test state on
 *  this mock cannot race a parallel test's — same door, distinct ledger. */
const identityOf = (bearer: string): unknown => {
	if (bearer.startsWith(TOKEN.admin)) return ME_ADMIN;
	if (bearer.startsWith(TOKEN.member)) return ME_MEMBER;
	return undefined;
};

/** GENERIC per-bearer surface for the transport-migrated specs: `__mock/seed` stores exact
 *  responses keyed by "METHOD /path" (with-query tried first, then without), `__mock/calls` returns
 *  every mutating request this bearer's server made. A spec seeds precisely the JSON its old
 *  page.route served — mechanical translation, no per-endpoint mock code, no shared mutable state. */
const seededByBearer = new Map<string, Map<string, unknown>>();
type Body = Record<string, unknown>;

const callsByBearer = new Map<string, Body[]>();
const seededOf = (bearer: string): Map<string, unknown> => {
	let m = seededByBearer.get(bearer);
	if (!m) {
		m = new Map();
		seededByBearer.set(bearer, m);
	}
	return m;
};
const callsOf = (bearer: string): Body[] => {
	let list = callsByBearer.get(bearer);
	if (!list) {
		list = [];
		callsByBearer.set(bearer, list);
	}
	return list;
};

/** The principals' names each bearer's catalog keeps (`__mock/names`), answered at the names door. */
type Name = { display_name: string | null; email: string | null };
const namesByBearer = new Map<string, Map<string, Name>>();
/** The actions each bearer's batch self-view answers `false` (`__mock/permissions`): by relation, or by
 *  `<kind> <id> <relation>`. Absent, an admin's bearer is allowed every action and a member's none. */
const deniedByBearer = new Map<string, Set<string>>();

const json = (data: unknown, status = 200): Response =>
	new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });

/** DEV-ONLY identity for a request that carries NO Authorization header.
 *
 *  Empty by default, so the contract every spec relies on is untouched: an absent bearer resolves to
 *  `''`, which `identityOf` does not know, and the mock 401s "exactly like the real catalog". It is set
 *  ONLY by `make dev-page`, which runs the app with auth OFF — no OIDC, no Dex, so the app forwards no
 *  bearer and every seeded read would 401 into an empty state. Rather than teach the mock to accept an
 *  anonymous caller (that would trade a test's fidelity for a developer's convenience), the dev loop
 *  names an identity out of band and the mock adopts it only when told to.
 *
 *  Read once at module scope: this is process configuration, not per-request state. */
const DEV_BEARER = process.env.MOCK_DEV_BEARER ?? '';

/** The warehouses of the project `acme` an unseeded read answers: `db1`, which every default table id
 *  opens with, `bronze`, `acme`, and `(staging)`, a warehouse named like a route group. */
const DEFAULT_WAREHOUSES = ['db1', 'bronze', 'acme', '(staging)'].map((id) => ({
	id,
	project: 'acme',
	bucket: id,
	root_uri: `s3://${id}`,
	status: 'active',
	created_at: '2026-07-01T00:00:00Z',
}));

Bun.serve({
	port: MOCK_CATALOG_PORT,
	async fetch(req: Request): Promise<Response> {
		const url = new URL(req.url);

		const bearer = (req.headers.get('authorization') ?? DEV_BEARER).replace(/^Bearer /, '');

		// The estate-admin door's identity lookup. `TOKEN.down` models a catalog outage, which must
		// fail CLOSED at the door rather than default open.
		if (url.pathname === '/management/v1/me') {
			if (bearer === TOKEN.down) return json({ detail: 'catalog unavailable' }, 502);
			const me = identityOf(bearer);
			return me ? json(me) : json({ detail: 'not authenticated' }, 401);
		}

		// The endpoint the query.live generator polls. since=N is a cursor == "events already seen"; we hand
		// back everything after it + the new cursor (== count), as the catalog reads its control stream.
		// The generator polls with the signed-in session's bearer, which selects the bucket.
		if (url.pathname === '/management/v1/events') {
			if ((modeByBearer.get(bearer) ?? 'ok') === 'forbidden') {
				return json({ detail: 'not authorized' }, 403);
			}
			const since = Number(url.searchParams.get('since') ?? '0');
			const list = eventsOf(bearer);
			return json({ events: list.slice(since), cursor: list.length, reset: false });
		}

		// ── the generic seeded surface (takes precedence: a seeding spec owns its bearer's world) ──
		if (!url.pathname.startsWith('/__mock/')) {
			const seeded = seededOf(bearer);
			const hit =
				seeded.get(`${req.method} ${url.pathname}${url.search}`) ??
				seeded.get(`${req.method} ${url.pathname}`);
			if (hit !== undefined) {
				// GETs are recorded too, with a null body. They used to be skipped, which quietly made
				// every `expect(await callTo(…)).toBeUndefined()` on a read UNFALSIFIABLE — the ledger
				// could not have shown the call even if it fired. Reads are half the contract here
				// (the #75 recovery probe must NOT run for a live table), so they have to be visible.
				const body =
					req.method === 'GET' ? null : ((await req.json().catch(() => null)) as Body | null);
				callsOf(bearer).push({ method: req.method, path: url.pathname + url.search, body });
				const h = hit as { status?: unknown; body?: unknown };
				// NUMERIC status only — upstream payloads may carry their own `status` field (Prometheus
				// answers `status: "success"`) and must pass through as plain bodies.
				return h && typeof h === 'object' && typeof h.status === 'number'
					? json(h.body ?? {}, h.status)
					: json(hit);
			}
		}

		// The names door: each key in the order asked, named where this bearer's directory names it and
		// `null` otherwise, as the catalog answers a key whose name is not the caller's to see.
		if (url.pathname === '/management/v1/principals/names' && req.method === 'POST') {
			const body = (await req.json().catch(() => null)) as { keys?: unknown } | null;
			callsOf(bearer).push({ method: req.method, path: url.pathname, body });
			const keys = Array.isArray(body?.keys) ? body.keys.map(String) : [];
			if (keys.length > 100) return json({ detail: 'at most 100 keys' }, 400);
			const directory = namesByBearer.get(bearer) ?? new Map<string, Name>();
			return json({
				names: keys.map((key) => ({
					key,
					display_name: directory.get(key)?.display_name ?? null,
					email: directory.get(key)?.email ?? null,
				})),
				complete: true,
			});
		}
		// The batch self-view: every action asked, allowed for an admin's bearer and refused for a
		// member's, less what the spec denied; more than 1000 pairs is refused as the catalog refuses it.
		if (url.pathname === '/management/v1/access/my-permissions' && req.method === 'POST') {
			const body = (await req.json().catch(() => null)) as {
				items?: { kind: string; id: string; relations?: string[] }[];
			} | null;
			callsOf(bearer).push({ method: req.method, path: url.pathname, body });
			const items = body?.items ?? [];
			const pairs = items.reduce((n, item) => n + (item.relations?.length ?? 0) + 1, 0);
			if (pairs > 1000) return json({ detail: 'more than 1000 checks' }, 400);
			const denied = deniedByBearer.get(bearer) ?? new Set<string>();
			const admin = bearer.startsWith(TOKEN.admin);
			return json({
				results: items.map(({ kind, id, relations = [] }) => ({
					kind,
					id,
					permissions: Object.fromEntries(
						relations.map((r) => [r, admin && !denied.has(r) && !denied.has(`${kind} ${id} ${r}`)]),
					),
				})),
			});
		}

		// One object's self-view: the grant and revoke actions the access form renders from, every one
		// allowed for an admin's bearer and refused for a member's, less what the spec denied. A spec that
		// means other verdicts seeds the door.
		const own =
			/^\/management\/v1\/(table|namespace|warehouse|projects)\/([^/]+)\/access\/my-permissions$/.exec(
				url.pathname,
			);
		if (own && req.method === 'POST') {
			const kind = own[1] === 'projects' ? 'project' : (own[1] ?? '');
			const id = decodeURIComponent(own[2] ?? '');
			const denied = deniedByBearer.get(bearer) ?? new Set<string>();
			const admin = bearer.startsWith(TOKEN.admin);
			const relations = [
				'can_get_metadata',
				'can_revoke_grant',
				...[
					'owner',
					'modifier',
					'writer',
					'reader',
					'describer',
					'creator',
					'maintainer',
					'classifier',
					'decider',
					'manage_grants',
					'pass_grants',
				].map((r) => `can_grant_${r}`),
			];
			return json({
				object: `${kind}:${id}`,
				subject: 'user:e2e',
				permissions: Object.fromEntries(
					relations.map((r) => [r, admin && !denied.has(r) && !denied.has(`${kind} ${id} ${r}`)]),
				),
			});
		}

		// The label doors, in memory per bearer (`../mock-labels.ts`); a seed for the same path wins.
		const labelled = await labelDoor(req, url, bearer);
		if (labelled) return labelled;
		const contract = contractDoor(req, url);
		if (contract) return contract;

		// The commit feed: a stream holding nothing, so the live commit cursor settles at its head and
		// stays there. A spec that shows commits answers the door itself (`page.route`).
		if (url.pathname === '/management/v1/commit-events' && req.method === 'GET') {
			return json({ events: [], cursor: 0, reset: false });
		}

		// ── the registry defaults (a spec that cares seeds its own; this keeps an unseeded read sane) ──
		// The trash door answers a name with no trash record the caller may see as the catalog does: a
		// 404 problem body, which discloses nothing about whether the name ever existed. A spec that
		// means a recoverable drop seeds the record.
		const tasks = /^\/management\/v1\/table\/([^/]+)\/tasks$/.exec(url.pathname);
		if (tasks && req.method === 'GET') {
			const id = decodeURIComponent(tasks[1] ?? '');
			return json(
				{
					type: 'https://lance.org/problems/tablenotfounderror',
					title: 'TableNotFoundError',
					status: 404,
					code: 4,
					detail: `table '${id}' not found`,
				},
				404,
			);
		}
		const nsTasks = /^\/management\/v1\/namespace\/([^/]+)\/tasks$/.exec(url.pathname);
		if (nsTasks && req.method === 'GET') {
			const id = decodeURIComponent(nsTasks[1] ?? '');
			return json(
				{
					type: 'https://lance.org/problems/namespacenotfounderror',
					title: 'NamespaceNotFoundError',
					status: 404,
					code: 1,
					detail: `namespace '${id}' not found`,
				},
				404,
			);
		}
		// A version's run: the catalog recorded no commit of a version no spec seeded, as for one written
		// before it kept provenance, and says so with the spec's own problem.
		const provenance = /^\/management\/v1\/table\/([^/]+)\/provenance$/.exec(url.pathname);
		if (provenance && req.method === 'GET') {
			const id = decodeURIComponent(provenance[1] ?? '');
			return json(
				{
					type: 'https://lance.org/problems/tableversionnotfounderror',
					title: 'TableVersionNotFoundError',
					status: 404,
					code: 11,
					detail: `no commit of version ${url.searchParams.get('version')} of table '${id}' is recorded`,
				},
				404,
			);
		}
		// A warehouse's trash holds nothing until a spec seeds a drop, as a warehouse nobody dropped from.
		if (/^\/management\/v1\/warehouses\/[^/]+\/trash$/.test(url.pathname) && req.method === 'GET') {
			return json({ objects: [] });
		}
		// A namespace page asks whether its namespace is there before reading its governance; one a spec
		// names is, unless the spec seeds otherwise.
		if (/^\/v1\/namespace\/[^/]+\/describe$/.test(url.pathname) && req.method === 'POST') {
			return json({ properties: {} });
		}
		if (url.pathname === '/v1/table') return json({ tables: ['db1$t'] });
		// The project the signed-in admin holds (`./session.ts`'s `ME_ADMIN`), whose Overview carries the
		// warehouses, namespaces and tables lists as tabs, and the warehouse `db1` every default table id
		// opens with. A list scoped to the project tells a row's project by the warehouses' records, so
		// without them no row would be the project's. A spec that means other warehouses seeds them.
		if (url.pathname === '/management/v1/projects/acme' && req.method === 'GET') {
			return json({
				project: 'acme',
				warehouses: DEFAULT_WAREHOUSES.map(({ id, bucket, status }) => ({ id, bucket, status })),
				admins: [],
			});
		}
		if (url.pathname === '/management/v1/warehouses' && req.method === 'GET') {
			return json({ warehouses: DEFAULT_WAREHOUSES });
		}
		// The projects the signed-in admin can see: the one project the default warehouses belong to.
		if (url.pathname === '/management/v1/projects' && req.method === 'GET') {
			return json({
				projects: [{ project: 'acme', warehouses: DEFAULT_WAREHOUSES.map(({ id }) => ({ id })) }],
			});
		}
		// The spec's ListNamespaces: the root's children are the warehouses, a warehouse's its
		// namespaces. The warehouses and namespaces pages list them alongside the table list, and an
		// unserved listing would leave them in their could-not-be-listed state, which is a different
		// assertion than the specs mean to make. EMPTY by default, deliberately: adding no row to
		// fixtures that never mentioned one. A spec that means warehouses or namespaces seeds them.
		if (/^\/v1\/namespace\/[^/]+\/list$/.test(url.pathname) && req.method === 'GET') {
			return json({ namespaces: [] });
		}
		// ── test control plane ──
		if (url.pathname === '/__mock/seed' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; routes: Record<string, unknown> };
			const seeded = seededOf(body.bearer);
			for (const [key, value] of Object.entries(body.routes)) seeded.set(key, value);
			return json({ ok: true, seeded: seeded.size });
		}
		if (url.pathname === '/__mock/names' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; names: Record<string, Name> };
			namesByBearer.set(body.bearer, new Map(Object.entries(body.names)));
			return json({ ok: true });
		}
		if (url.pathname === '/__mock/permissions' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; deny: string[] };
			deniedByBearer.set(body.bearer, new Set(body.deny));
			return json({ ok: true });
		}
		if (url.pathname === '/__mock/calls' && req.method === 'GET') {
			return json({ calls: callsOf(bearer) });
		}
		if (url.pathname === '/__mock/add' && req.method === 'POST') {
			const body = (await req.json().catch(() => ({}))) as Partial<ControlEvent> & {
				bearer?: string;
			};
			const list = eventsOf(body.bearer ?? TOKEN.admin);
			list.push({
				event_id: `evt-${list.length + 1}`,
				occurred_at: '2026-07-23T10:30:00Z',
				action: body.action ?? 'grant_added',
				object_type: body.object_type ?? 'grant',
				object_id: body.object_id ?? 'table:db1$t',
				actor: body.actor ?? 'user:alice',
				extra: body.extra ?? {},
				object_name: body.object_name ?? null,
			});
			return json({ ok: true, cursor: list.length });
		}
		if (url.pathname === '/__mock/mode' && req.method === 'POST') {
			const body = (await req.json().catch(() => ({}))) as { mode?: string; bearer?: string };
			const next = body.mode === 'forbidden' ? ('forbidden' as const) : ('ok' as const);
			modeByBearer.set(body.bearer ?? TOKEN.admin, next);
			return json({ ok: true, mode: next });
		}
		if (url.pathname === '/__mock/reset' && req.method === 'POST') {
			// Resets ONE bucket (the caller's own scope) — a global wipe would race every other worker.
			const body = (await req.json().catch(() => ({}))) as { bearer?: string };
			const bucket = body.bearer ?? TOKEN.admin;
			eventsOf(bucket).length = 0;
			modeByBearer.set(bucket, 'ok');
			return json({ ok: true });
		}
		return json({ detail: 'not found' }, 404);
	},
});
