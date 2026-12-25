// The mock catalog of the `admin` tests. A test sets its answers and events through `/__mock/*`. The tests run in
// parallel against this one server, so all state is kept per bearer. Add no path that the catalog does not have.

import { contractDoor } from '../mock-contracts';
import { labelDoor } from '../mock-labels';
import { mayDo, SELF_VIEW_PATH, selfViewDoor } from '../mock-permissions';
import { TABLES_PATH, tablesDoor } from '../mock-tables';
import { ME_ADMIN, ME_MEMBER, TOKEN } from './session';
import { MOCK_CATALOG_PORT } from './ports';
import { warehouse } from '../warehouse';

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

/** Who a bearer is. Only its start is compared, so that a test can add its own id to it. */
const identityOf = (bearer: string): unknown => {
	if (bearer.startsWith(TOKEN.admin)) return ME_ADMIN;
	if (bearer.startsWith(TOKEN.member)) return ME_MEMBER;
	return undefined;
};

/** The answers set through `/__mock/seed`, by "METHOD /path". A key with the query wins over one without it. */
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
/** As the catalog answers a table's describe: these are left out unless the detailed metadata is asked for. */
const DETAILED = ['version', 'schema', 'stats', 'metadata', 'is_only_declared'];
const answered = (url: URL, body: unknown): unknown =>
	/^\/v1\/table\/[^/]+\/describe$/.test(url.pathname) &&
	url.searchParams.get('load_detailed_metadata') !== 'true'
		? Object.fromEntries(Object.entries(body as Body).filter(([key]) => !DETAILED.includes(key)))
		: body;
const callsOf = (bearer: string): Body[] => {
	let list = callsByBearer.get(bearer);
	if (!list) {
		list = [];
		callsByBearer.set(bearer, list);
	}
	return list;
};

/** The people's names set through `/__mock/names`. */
type Name = { display_name: string | null; email: string | null };
const namesByBearer = new Map<string, Map<string, Name>>();
/** The actions refused through `/__mock/permissions`: a relation, or `<kind> <id> <relation>`. An admin's bearer may do
 *  everything else, a member's nothing. */
const deniedByBearer = new Map<string, Set<string>>();

const json = (data: unknown, status = 200): Response =>
	new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });

/** The warehouses of the project `acme` when a test sets none. The default table's id starts with `db1`, and `(staging)`
 *  has the form of a SvelteKit route group. */
const DEFAULT_WAREHOUSES = ['db1', 'bronze', 'acme', '(staging)'].map((id) => warehouse(id));

Bun.serve({
	port: MOCK_CATALOG_PORT,
	async fetch(req: Request): Promise<Response> {
		const url = new URL(req.url);

		const bearer = (req.headers.get('authorization') ?? '').replace(/^Bearer /, '');

		if (url.pathname === '/management/v1/me') {
			const me = identityOf(bearer);
			return me ? json(me) : json({ detail: 'not authenticated' }, 401);
		}

		// `since` counts the events already read, and so does the cursor in the answer.
		if (url.pathname === '/management/v1/events') {
			if ((modeByBearer.get(bearer) ?? 'ok') === 'forbidden') {
				return json({ detail: 'not authorized' }, 403);
			}
			const since = Number(url.searchParams.get('since') ?? '0');
			const list = eventsOf(bearer);
			return json({ events: list.slice(since), cursor: list.length, reset: false });
		}

		if (url.pathname === TABLES_PATH && req.method === 'GET') {
			const estate = seededOf(bearer).get(`GET ${TABLES_PATH}`) ?? { tables: ['db1$t'] };
			return tablesDoor(url, estate, bearer);
		}

		// An answer that a test set wins over every default below.
		if (!url.pathname.startsWith('/__mock/')) {
			const seeded = seededOf(bearer);
			const hit =
				seeded.get(`${req.method} ${url.pathname}${url.search}`) ??
				seeded.get(`${req.method} ${url.pathname}`);
			if (hit !== undefined) {
				// Reads are recorded too: some tests check that a read was not made.
				const body =
					req.method === 'GET' ? null : ((await req.json().catch(() => null)) as Body | null);
				callsOf(bearer).push({ method: req.method, path: url.pathname + url.search, body });
				const h = hit as { status?: unknown; body?: unknown };
				// Only a number is an HTTP status: some of the catalog's bodies have a `status` text of their own.
				return h && typeof h === 'object' && typeof h.status === 'number'
					? json(h.body ?? {}, h.status)
					: json(answered(url, hit));
			}
		}

		// In the order asked. The catalog answers `null` for a name that the reader may not see.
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
		if (url.pathname === SELF_VIEW_PATH && req.method === 'POST') {
			const body: unknown = await req.json().catch(() => null);
			callsOf(bearer).push({ method: req.method, path: url.pathname, body });
			return selfViewDoor(body, bearer, deniedByBearer.get(bearer));
		}

		// What the reader may do on one object. It lists only the grant and revoke actions.
		const own =
			/^\/management\/v1\/(table|namespace|warehouse|projects)\/([^/]+)\/access\/my-permissions$/.exec(
				url.pathname,
			);
		if (own && req.method === 'POST') {
			const kind = own[1] === 'projects' ? 'project' : (own[1] ?? '');
			const id = decodeURIComponent(own[2] ?? '');
			const denied = deniedByBearer.get(bearer) ?? new Set<string>();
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
					'registrar',
					'maintainer',
					'classifier',
					'tagger',
					'security_admin',
					'role_creator',
					'decider',
					'manage_grants',
					'pass_grants',
				].map((r) => `can_grant_${r}`),
			];
			return json({
				object: `${kind}:${id}`,
				subject: 'user:e2e',
				permissions: Object.fromEntries(
					relations.map((relation) => [relation, mayDo(bearer, denied, { kind, id, relation })]),
				),
			});
		}

		const labelled = await labelDoor(req, url, bearer);
		if (labelled) return labelled;
		const contract = contractDoor(req, url);
		if (contract) return contract;

		const commitsOf = /^\/management\/v1\/projects\/([^/]+)\/commits$/.exec(url.pathname)?.[1];
		if (commitsOf !== undefined && req.method === 'GET') {
			return json({ project: commitsOf, commits: [], complete: true, page_token: null });
		}
		// No commits. A test that shows some answers this path with `page.route`.
		if (url.pathname === '/management/v1/commit-events' && req.method === 'GET') {
			return json({ events: [], cursor: 0, reset: false });
		}

		if (url.pathname === '/management/v1/events-owed/refused' && req.method === 'GET') {
			return json({ events: [], next: null });
		}

		// Every table has five rows, and every condition matches two of them.
		if (/^\/v1\/table\/[^/]+\/count_rows$/.test(url.pathname) && req.method === 'POST') {
			const body = (await req.json().catch(() => null)) as Body | null;
			callsOf(bearer).push({ method: req.method, path: url.pathname, body });
			return json(body?.predicate === undefined ? 5 : 2);
		}

		// The catalog's 404 for a name that was not dropped, or that the reader may not see.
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
		// The catalog's answer for a version whose commit it did not record. Without a version it is asked for the last write,
		// which every table's page asks, and a table made before the catalog recorded any has none.
		const provenance = /^\/management\/v1\/table\/([^/]+)\/provenance$/.exec(url.pathname);
		if (provenance && req.method === 'GET') {
			const id = decodeURIComponent(provenance[1] ?? '');
			const version = url.searchParams.get('version');
			return json(
				{
					type: 'https://lance.org/problems/tableversionnotfounderror',
					title: 'TableVersionNotFoundError',
					status: 404,
					code: 11,
					detail: `no ${version === null ? 'write' : `commit of version ${version}`} of ${id} is recorded`,
				},
				404,
			);
		}
		if (
			/^\/management\/v1\/warehouses\/[^/]+\/statistics$/.test(url.pathname) &&
			req.method === 'GET'
		) {
			return json({ tables: 0, namespaces: 0 });
		}
		const guarded = /^\/management\/v1\/namespace\/([^/]+)\/protection$/.exec(url.pathname);
		if (guarded && req.method === 'GET') {
			return json({ id: decodeURIComponent(guarded[1] ?? ''), protected: false, set_by: null });
		}
		if (/^\/management\/v1\/warehouses\/[^/]+\/trash$/.test(url.pathname) && req.method === 'GET') {
			return json({ objects: [] });
		}
		if (
			/^\/management\/v1\/table\/[^/]+\/branches\/deleted\/list$/.test(url.pathname) &&
			req.method === 'POST'
		) {
			return json({ branches: [], grace_days: 7 });
		}
		// Every namespace exists unless a test says otherwise.
		if (/^\/v1\/namespace\/[^/]+\/describe$/.test(url.pathname) && req.method === 'POST') {
			return json({ properties: {} });
		}
		// A project's record names the warehouses that the listing of projects gives it, whether or not a test set that one.
		const record = /^\/management\/v1\/projects\/([^/]+)$/.exec(url.pathname);
		if (record && req.method === 'GET') {
			const listing = seededOf(bearer).get('GET /management/v1/projects') as
				| { projects?: { project: string }[] }
				| undefined;
			const listed = listing?.projects?.find(
				(p) => p.project === decodeURIComponent(record[1] ?? ''),
			);
			if (listed) return json(listed);
		}
		// The project of `ME_ADMIN`. A project's lists read its warehouses, so without them they would be empty.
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
		if (url.pathname === '/management/v1/projects' && req.method === 'GET') {
			return json({
				projects: [
					{
						project: 'acme',
						warehouses: DEFAULT_WAREHOUSES.map(({ id, bucket, status }) => ({
							id,
							bucket,
							status,
						})),
						admins: [],
					},
				],
			});
		}
		// Without an answer the pages would say that the listing failed.
		if (/^\/v1\/namespace\/[^/]+\/list$/.test(url.pathname) && req.method === 'GET') {
			return json({ namespaces: [] });
		}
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
				occurred_at: body.occurred_at ?? '2023-05-10T10:30:00Z',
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
			// Clears one bearer's state only, because other tests are running.
			const body = (await req.json().catch(() => ({}))) as { bearer?: string };
			const bucket = body.bearer ?? TOKEN.admin;
			eventsOf(bucket).length = 0;
			modeByBearer.set(bucket, 'ok');
			return json({ ok: true });
		}
		return json({ detail: 'not found' }, 404);
	},
});
