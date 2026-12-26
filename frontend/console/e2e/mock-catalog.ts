// The mock catalog of the tests in `projects`, `settings`, `activity` and `home`. A test sets answers with `/__mock/seed`
// and reads the writes it made at `/__mock/calls`. The access pages have a small tuple store: `/__mock/access` returns the
// requests received, and `/__mock/access/tuple` adds a tuple.
//
// The tests run in parallel against this one server, so all state is kept per bearer.

import { contractDoor } from './mock-contracts';
import { labelDoor } from './mock-labels';
import { SELF_VIEW_PATH, selfViewDoor } from './mock-permissions';
import { TABLES_PATH, tablesDoor } from './mock-tables';
import { MOCK_CATALOG_PORT } from './ports';
import {
	allows,
	answered,
	DSL,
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
	object_name: string | null;
	actor: string | null;
	extra: Record<string, unknown>;
};

/** The access requests received. */
type AccessState = {
	extraTuples: FixtureTuple[];
	written: Body[];
	deleted: FixtureTuple[];
	listUsersBodies: Body[];
	listObjectsBody: Body | null;
	simulateBodies: Body[];
	/** Set through `/__mock/access/config`: every write is then refused with 403. */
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
			listUsersBodies: [],
			listObjectsBody: null,
			simulateBodies: [],
			failWrites: false,
		};
		accessStates.set(bearer, state);
	}
	return state;
};

/** The tuples of a bearer's store. */
const storeOf = ({ extraTuples, deleted }: AccessState): FixtureTuple[] =>
	[...TUPLES, ...extraTuples].map(answered).filter((t) => !deleted.some((d) => sameTuple(d, t)));

/** The question of a request, about the object that its name names. */
const questionOf = (body: Body): Pick<FixtureTuple, 'user' | 'relation' | 'object'> => {
	const user = String(body.user ?? '');
	return {
		user: user.includes(':') ? user : `user:${user}`,
		relation: String(body.relation ?? ''),
		object: held(String(body.object ?? '')),
	};
};

const sameTuple = (a: FixtureTuple, b: FixtureTuple): boolean =>
	a.user === b.user && a.relation === b.relation && a.object === b.object;

const eventsByBearer = new Map<string, ControlEvent[]>();
const eventsOf = (bearer: string): ControlEvent[] => {
	let list = eventsByBearer.get(bearer);
	if (!list) {
		list = [];
		eventsByBearer.set(bearer, list);
	}
	return list;
};
/** How often each bearer has read the events. The page takes its first read as the starting point, so a test must wait for
 *  it before it adds an event. */
const probesByBearer = new Map<string, number>();

/** The answers set through `/__mock/seed`, by "METHOD /path". A key with the query wins over one without it. */
const seededByBearer = new Map<string, Map<string, unknown>>();
/** Every request except GET, by bearer. */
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

/** Small, so that a page which reads only the first part of a listing fails its test. */
const TUPLES_PER_PAGE = 3;

Bun.serve({
	port: MOCK_CATALOG_PORT,
	async fetch(req: Request): Promise<Response> {
		const url = new URL(req.url);
		const bearer = (req.headers.get('authorization') ?? '').replace(/^Bearer /, '');

		if (url.pathname === '/__mock/seed' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; routes: Record<string, unknown> };
			const seeded = seededOf(body.bearer);
			for (const [key, value] of Object.entries(body.routes)) seeded.set(key, value);
			return json({ ok: true, seeded: seeded.size });
		}
		if (url.pathname === '/__mock/calls' && req.method === 'GET') {
			return json({ calls: callsOf(bearer) });
		}
		if (url.pathname === '/__mock/access' && req.method === 'GET') {
			return json({ ...accessStateOf(bearer), eventProbes: probesByBearer.get(bearer) ?? 0 });
		}
		if (url.pathname === '/__mock/access/config' && req.method === 'POST') {
			const body = (await req.json()) as { bearer: string; failWrites?: boolean };
			accessStateOf(body.bearer).failWrites = body.failWrites ?? false;
			return json({ ok: true });
		}
		// Adds a tuple as if someone else had written it. The catalog also sends an event for such a write; add it with
		// `/__mock/add`.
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
				occurred_at: body.occurred_at ?? '2023-05-10T10:30:00Z',
				action: body.action ?? 'grant_added',
				object_type: body.object_type ?? 'grant',
				object_id: body.object_id ?? 'table:db1$t',
				object_name: body.object_name ?? null,
				actor: body.actor ?? 'user:alice',
				extra: body.extra ?? {},
			});
			return json({ ok: true, cursor: list.length });
		}

		// `since` counts the events already read, and so does the cursor in the answer.
		if (url.pathname === '/management/v1/events') {
			if (!bearer) return json({ detail: 'not authenticated' }, 401);
			probesByBearer.set(bearer, (probesByBearer.get(bearer) ?? 0) + 1);
			const since = Number(url.searchParams.get('since') ?? '0');
			const list = eventsOf(bearer);
			return json({ events: list.slice(since), cursor: list.length, reset: false });
		}

		// An answer that a test set wins over the defaults below.
		const seededHere = seededOf(bearer);
		const isSeeded =
			seededHere.has(`${req.method} ${url.pathname}${url.search}`) ||
			seededHere.has(`${req.method} ${url.pathname}`);
		// No commits.
		const commitsOf = /^\/management\/v1\/projects\/([^/]+)\/commits$/.exec(url.pathname)?.[1];
		if (!isSeeded && commitsOf !== undefined && req.method === 'GET') {
			return json({ project: commitsOf, commits: [], complete: true, page_token: null });
		}
		if (!isSeeded && url.pathname === '/management/v1/commit-events' && req.method === 'GET') {
			return json({ events: [], cursor: 0, reset: false });
		}
		if (!isSeeded && url.pathname.startsWith('/management/v1/access/')) {
			const state = accessStateOf(bearer);
			if (url.pathname === SELF_VIEW_PATH && req.method === 'POST') {
				return selfViewDoor(await req.json(), bearer);
			}
			if (url.pathname === '/management/v1/access/model') {
				return json({ dsl: DSL, authorization_model_id: '01MODEL', conditions: MODEL_CONDITIONS });
			}
			if (url.pathname === '/management/v1/access/tuples') {
				if (req.method === 'GET') {
					const object = url.searchParams.get('object');
					let tuples = storeOf(state);
					if (object) tuples = tuples.filter((t) => t.object === held(object));
					const user = url.searchParams.get('user');
					const objectType = url.searchParams.get('object_type');
					if (user) tuples = tuples.filter((t) => t.user === user);
					if (objectType) tuples = tuples.filter((t) => t.object.startsWith(`${objectType}:`));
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
				// The catalog stores a write that names a table on the table's uuid object. A delete names the stored tuple.
				return json(req.method === 'POST' ? answered(body) : body);
			}
			if (url.pathname === '/management/v1/access/check' && req.method === 'POST') {
				const asked = questionOf((await req.json()) as Body);
				return json({
					allowed: allows(storeOf(state), asked),
					checked: { ...asked, name: NAMES[asked.object] ?? null },
				});
			}
			if (url.pathname === '/management/v1/access/list-users' && req.method === 'POST') {
				const body = (await req.json()) as Body;
				state.listUsersBodies.push(body);
				const { relation, object } = questionOf(body);
				const store = storeOf(state);
				const people = new Set(store.map((t) => t.user).filter((u) => u.startsWith('user:')));
				// The catalog lists who sees a container by a grant on it or above it, and says that a grant inside shows it too.
				const beneath = relation === 'can_get_metadata' && !object.startsWith('table:');
				const holds = beneath ? 'reader' : relation;
				return json({
					users: [...people].filter((user) => allows(store, { user, relation: holds, object })),
					object,
					name: NAMES[object] ?? null,
					relation,
					user_type: 'user',
					user_relation: null,
					truncated: false,
					also_held_beneath: beneath,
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
				const body = (await req.json()) as Body & { hypothetical: FixtureTuple[] };
				state.simulateBodies.push(body);
				const asked = questionOf(body);
				const store = storeOf(state);
				const hypothetical = body.hypothetical.map(answered);
				return json({
					allowed: allows([...store, ...hypothetical], asked),
					baseline: allows(store, asked),
					checked: { ...asked, name: NAMES[asked.object] ?? null },
					hypothetical,
				});
			}
		}
		if (url.pathname === TABLES_PATH && req.method === 'GET') {
			const estate = seededOf(bearer).get(`GET ${TABLES_PATH}`) ?? { tables: [NAMES[TABLE]] };
			return tablesDoor(url, estate, bearer);
		}

		if (!isSeeded) {
			const labelled = await labelDoor(req, url, bearer);
			if (labelled) return labelled;
			const contract = contractDoor(req, url);
			if (contract) return contract;
		}

		// Recorded even without a set answer, so that a test can check that a write was not made.
		if (req.method !== 'GET') {
			const body = (await req.json().catch(() => null)) as Body | null;
			callsOf(bearer).push({ method: req.method, path: url.pathname + url.search, body });
		}
		const seeded = seededOf(bearer);
		const hit =
			seeded.get(`${req.method} ${url.pathname}${url.search}`) ??
			seeded.get(`${req.method} ${url.pathname}`);
		if (hit === undefined) {
			// The catalog's answer to a bearer it does not know.
			return url.pathname === '/management/v1/me'
				? json({ detail: 'not authenticated' }, 401)
				: json({ detail: `unstubbed ${req.method} ${url.pathname}` }, 404);
		}
		const shaped = hit as { status?: unknown; body?: unknown };
		// Only a number is an HTTP status: a warehouse's body has `status: "active"` of its own.
		return shaped && typeof shaped === 'object' && typeof shaped.status === 'number'
			? json(shaped.body ?? {}, shaped.status)
			: json(hit);
	},
});
