// A tiny in-memory stand-in for the CATALOG the estate pages call (`/management/v1/me`, the project
// registry and its warehouse writes, the `/management/v1/access` surface, the control-event feed and
// the commit feed), served at `/api/catalog` behind the e2e edge (`edge.ts`).
//
// The mechanism is GENERIC and per-BEARER: `__mock/seed` stores exact responses under "METHOD /path"
// (with-query tried first, then without) and `__mock/calls` returns every mutating request that bearer
// made, so a spec seeds precisely the JSON it wants and reads back the wire bodies. The settings suite
// needs more than seeds: the FGA canvas reads a STORE it also writes to, so its assertions are about what
// the surface RECEIVED (`__mock/access`) and about a tuple landing from elsewhere (`__mock/access/tuple`).
//
// EVERYTHING is keyed by the BEARER, never by shared server state: the suite is fullyParallel, and
// session.ts signs each test in with its own token, so nothing is shared.

import { contractDoor } from './mock-contracts';
import { labelDoor } from './mock-labels';
import { MOCK_CATALOG_PORT } from './ports';
import {
	answered,
	DSL,
	EXPAND_TREE,
	held,
	MODEL_CONDITIONS,
	NAMES,
	OTHER_TABLE,
	TABLE,
	TUPLES,
	type FixtureTuple,
} from './settings/access-fixtures';

type Body = Record<string, unknown>;

type ControlEvent = {
	event_id: string;
	occurred_at: string;
	action: string;
	object_type: string;
	object_id: string;
	actor: string | null;
	extra: Record<string, unknown>;
};

/** What one test's access surface did — request shapes recorded per bearer. */
type AccessState = {
	extraTuples: FixtureTuple[];
	written: Body[];
	deleted: FixtureTuple[];
	expandBody: Body | null;
	listUsersBodies: Body[];
	listObjectsBody: Body | null;
	simulateBodies: Body[];
	/** Set via `__mock/access/config`: the next write 403s — the denied-form lever (a failed write must
	 *  be NAMED, never rolled into a fake success). */
	failWrites: boolean;
};

const accessStates = new Map<string, AccessState>();
const accessStateOf = (bearer: string): AccessState => {
	let state = accessStates.get(bearer);
	if (!state) {
		state = {
			extraTuples: [],
			written: [],
			deleted: [],
			expandBody: null,
			listUsersBodies: [],
			listObjectsBody: null,
			simulateBodies: [],
			failWrites: false,
		};
		accessStates.set(bearer, state);
	}
	return state;
};

const sameTuple = (a: FixtureTuple, b: FixtureTuple): boolean =>
	a.user === b.user && a.relation === b.relation && a.object === b.object;

/** Control events, per bearer like everything mutable here — a spec that moves ITS cursor must never
 *  appear in a parallel spec's feed. */
const eventsByBearer = new Map<string, ControlEvent[]>();
const eventsOf = (bearer: string): ControlEvent[] => {
	let list = eventsByBearer.get(bearer);
	if (!list) {
		list = [];
		eventsByBearer.set(bearer, list);
	}
	return list;
};
/** How many times each bearer's server has polled `/management/v1/events`. The live-update spec waits for >=1
 *  before injecting its event: the control cursor SWALLOWS whatever its first successful probe sees
 *  (that read is the baseline, not a move — feeds.api.ts), so an event injected before the first
 *  probe lands would be absorbed and the spec would time out flakily instead of testing the tick. */
const probesByBearer = new Map<string, number>();

/** Exact responses a spec seeded for ITS bearer, keyed "METHOD /path" (query included or not). */
const seededByBearer = new Map<string, Map<string, unknown>>();
/** Every non-GET that bearer's app server made — the ledger a spec reads back to pin wire bodies. */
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

const json = (data: unknown, status = 200): Response =>
	new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });

/** How many tuples the mock's tuples door answers at a time. */
const TUPLES_PER_PAGE = 3;

Bun.serve({
	port: MOCK_CATALOG_PORT,
	async fetch(req: Request): Promise<Response> {
		const url = new URL(req.url);
		const bearer = (req.headers.get('authorization') ?? '').replace(/^Bearer /, '');

		// ── test control plane ──
		if (url.pathname === '/__mock/seed' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; routes: Record<string, unknown> };
			const seeded = seededOf(body.bearer);
			for (const [key, value] of Object.entries(body.routes)) seeded.set(key, value);
			return json({ ok: true, seeded: seeded.size });
		}
		if (url.pathname === '/__mock/calls' && req.method === 'GET') {
			return json({ calls: callsOf(bearer) });
		}
		// No `__mock/reset`: a bearer is minted per TEST, so
		// every bucket here is already single-use and a reset would have no state to clear. An endpoint
		// no spec drives is test infrastructure nothing verifies.

		if (url.pathname === '/__mock/access' && req.method === 'GET') {
			return json({ ...accessStateOf(bearer), eventProbes: probesByBearer.get(bearer) ?? 0 });
		}
		if (url.pathname === '/__mock/access/config' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; failWrites?: boolean };
			accessStateOf(body.bearer).failWrites = body.failWrites ?? false;
			return json({ ok: true });
		}
		// A tuple landing from ELSEWHERE (another admin, the grant API, a bootstrap job): visible only to
		// the given bearer's reads, so a parallel test's canvas cannot inherit it. Pair with `__mock/add`
		// to move the control cursor — landing a grant AND announcing it is exactly what the real catalog
		// does (access_admin emits `grant_added` on every raw-tuple write).
		if (url.pathname === '/__mock/access/tuple' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; tuple: FixtureTuple };
			accessStateOf(body.bearer).extraTuples.push(answered(body.tuple));
			return json({ ok: true });
		}
		if (url.pathname === '/__mock/add' && req.method === 'POST') {
			const body = (await req.json().catch(() => ({}))) as Partial<ControlEvent> & {
				bearer?: string;
			};
			const list = eventsOf(body.bearer ?? '');
			list.push({
				event_id: `evt-${list.length + 1}`,
				occurred_at: '2026-07-23T10:30:00Z',
				action: body.action ?? 'grant_added',
				object_type: body.object_type ?? 'grant',
				object_id: body.object_id ?? 'table:db1$t',
				actor: body.actor ?? 'user:alice',
				extra: body.extra ?? {},
			});
			return json({ ok: true, cursor: list.length });
		}

		// ── the control-plane cursor + the audit gate probe ──
		// `since=N` is a cursor == "events already seen"; hand back everything after it plus the new head
		// (== count), as the catalog reads its control stream. `feeds.api.ts`'s generator polls with
		// the signed-in session's bearer, which selects the bucket. The audit trail's estate-admin gate
		// probes the SAME endpoint with a past-any-head cursor, so an unknown bearer must 403 here or the
		// gate would default open.
		if (url.pathname === '/management/v1/events') {
			if (!bearer) return json({ detail: 'not authenticated' }, 401);
			probesByBearer.set(bearer, (probesByBearer.get(bearer) ?? 0) + 1);
			const since = Number(url.searchParams.get('since') ?? '0');
			const list = eventsOf(bearer);
			return json({ events: list.slice(since), cursor: list.length, reset: false });
		}

		// ── the /management/v1/access surface (the FGA workbench's data functions land here) ──
		// A seed for the same path still wins — it is checked below, and a seeding spec owns its bearer's
		// world — but these defaults are what let the workbench spec assert a WORKFLOW rather than
		// re-state the catalog on every test.
		const seededHere = seededOf(bearer);
		const isSeeded =
			seededHere.has(`${req.method} ${url.pathname}${url.search}`) ||
			seededHere.has(`${req.method} ${url.pathname}`);
		// The commit feed: a stream holding nothing, so the live commit cursor settles at its head and
		// stays there; a seed for it wins.
		if (!isSeeded && url.pathname === '/management/v1/commit-events' && req.method === 'GET') {
			return json({ events: [], cursor: 0, reset: false });
		}
		if (!isSeeded && url.pathname.startsWith('/management/v1/access/')) {
			const state = accessStateOf(bearer);
			if (url.pathname === '/management/v1/access/model') {
				return json({ dsl: DSL, authorization_model_id: '01MODEL', conditions: MODEL_CONDITIONS });
			}
			if (url.pathname === '/management/v1/access/tuples') {
				if (req.method === 'GET') {
					const object = url.searchParams.get('object');
					let tuples = [...TUPLES, ...state.extraTuples]
						.map(answered)
						.filter((t) => !state.deleted.some((d) => sameTuple(d, t)));
					if (object) tuples = tuples.filter((t) => t.object === held(object));
					// The catalog's Read with a subject: `user` exactly, on objects of `object_type`.
					const user = url.searchParams.get('user');
					const objectType = url.searchParams.get('object_type');
					if (user) tuples = tuples.filter((t) => t.user === user);
					if (objectType) tuples = tuples.filter((t) => t.object.startsWith(`${objectType}:`));
					// PAGED, as the catalog's door is (it answers at most `page_size` tuples and a continuation):
					// three to a page here, so every read of more than three spans pages, and a reader that
					// stopped at the first would show part of the store as all of it.
					const from = Number(url.searchParams.get('continuation') ?? 0);
					const to = from + TUPLES_PER_PAGE;
					return json({
						tuples: tuples.slice(from, to),
						continuation: to < tuples.length ? String(to) : null,
					});
				}
				if (state.failWrites) return json({ detail: 'forbidden' }, 403);
				const body = (await req.json()) as FixtureTuple;
				if (req.method === 'POST') state.written.push(body as unknown as Body);
				if (req.method === 'DELETE') state.deleted.push(body);
				// A write is stored on the uuid object a name resolves to; a delete names the stored tuple.
				return json(req.method === 'POST' ? answered(body) : body);
			}
			if (url.pathname === '/management/v1/access/check' && req.method === 'POST') {
				const body = (await req.json()) as Body;
				const user = String(body.user ?? '');
				const object = held(String(body.object ?? ''));
				const subject = user.includes(':') ? user : `user:${user}`;
				// Answered from the store by the object the name resolved to, as the catalog's check is: a check naming
				// a table by its name answers what the store holds on that table's uuid object.
				const holds = [...TUPLES, ...state.extraTuples]
					.map(answered)
					.some((t) => t.object === object && t.user === subject);
				return json({
					allowed: holds,
					checked: {
						user: subject,
						relation: body.relation,
						object,
						name: NAMES[object] ?? null,
					},
				});
			}
			if (url.pathname === '/management/v1/access/expand' && req.method === 'POST') {
				state.expandBody = (await req.json()) as Body;
				return json({
					tree: EXPAND_TREE,
					object: TABLE,
					name: NAMES[TABLE],
					relation: 'can_read_data',
					depth: 3,
				});
			}
			if (url.pathname === '/management/v1/access/list-users' && req.method === 'POST') {
				state.listUsersBodies.push((await req.json()) as Body);
				return json({
					users: ['user:alice', 'user:bob', 'role:validators#assignee'],
					object: TABLE,
					name: NAMES[TABLE],
					relation: 'reader',
					user_type: 'user',
					user_relation: null,
					truncated: false,
				});
			}
			if (url.pathname === '/management/v1/access/list-objects' && req.method === 'POST') {
				state.listObjectsBody = (await req.json()) as Body;
				return json({
					objects: [TABLE, OTHER_TABLE],
					names: { [TABLE]: NAMES[TABLE], [OTHER_TABLE]: NAMES[OTHER_TABLE] },
					user: 'user:alice',
					relation: 'can_read_data',
					type: 'table',
				});
			}
			if (url.pathname === '/management/v1/access/simulate' && req.method === 'POST') {
				state.simulateBodies.push((await req.json()) as Body);
				return json({
					allowed: true,
					baseline: false,
					checked: { user: 'user:carol', relation: 'reader', object: TABLE, name: NAMES[TABLE] },
					hypothetical: [{ user: 'user:carol', relation: 'reader', object: TABLE }],
				});
			}
		}
		// The catalog registry the workbench offers as one-click graph seeds. A spec that cares seeds it;
		// this keeps an unseeded read from rendering the honest-but-irrelevant "registry unavailable".
		if (!isSeeded && url.pathname === '/v1/table' && req.method === 'GET') {
			return json({ tables: ['db1$t'] });
		}

		// The label doors, in memory per bearer (`mock-labels.ts`); a seed for the same path wins.
		if (!isSeeded) {
			const labelled = await labelDoor(req, url, bearer);
			if (labelled) return labelled;
			const contract = contractDoor(req, url);
			if (contract) return contract;
		}

		// ── the seeded surface ──
		// Recorded BEFORE the lookup, hit or miss: "no tuple was ever written" is only a real assertion
		// if a write the spec never seeded would still show up in the ledger.
		if (req.method !== 'GET') {
			const body = (await req.json().catch(() => null)) as Body | null;
			callsOf(bearer).push({ method: req.method, path: url.pathname + url.search, body });
		}
		const seeded = seededOf(bearer);
		const hit =
			seeded.get(`${req.method} ${url.pathname}${url.search}`) ??
			seeded.get(`${req.method} ${url.pathname}`);
		if (hit === undefined) {
			// An unseeded identity is the catalog's own answer to an unknown bearer, and the app must
			// degrade on it (navbar signed-out, gallery told nothing) rather than 500.
			return url.pathname === '/management/v1/me'
				? json({ detail: 'not authenticated' }, 401)
				: json({ detail: `unstubbed ${req.method} ${url.pathname}` }, 404);
		}
		const shaped = hit as { status?: unknown; body?: unknown };
		// NUMERIC status only — an upstream payload carries its own `status` field (a warehouse record
		// answers `status: "active"`, Prometheus answers `status: "success"`), and a STRING one must pass
		// through as a plain body. Keying on the key's presence made `"active"` the HTTP status.
		return shaped && typeof shaped === 'object' && typeof shaped.status === 'number'
			? json(shaped.body ?? {}, shaped.status)
			: json(hit);
	},
});
