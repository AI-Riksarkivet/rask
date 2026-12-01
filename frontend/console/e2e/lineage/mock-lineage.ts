// A tiny in-memory stand-in for LINEAGE, served at `/api/lineage` behind the e2e edge: the DLQ outbox
// surfaces, the only doors the console reads there. The commit feed every live panel re-reads on is the
// catalog's, answered by the catalog mocks.
//
// Everything else answers 502, which is what the catalog door proxy itself returns when the upstream is
// unreachable — so any request a spec has NOT mocked sees the same status it saw before this server
// existed, and no spec silently changes meaning because a mock started answering.

import { MOCK_LINEAGE_PORT } from '../ports';

/** One staged event in the transactional outbox, as `/admin/dlq` reports it. */
type DlqEvent = {
	run_id: string;
	event_type: string | null;
	job: string | null;
	outputs: string[];
	inputs: string[];
	parseable: boolean;
};

// ── the transport-round surfaces, keyed so parallel workers cannot collide ────────────────────────
// The outbox is per BEARER (the admin suite mints one per test — `session.ts`).
const dlqByBearer = new Map<string, DlqEvent[]>();
/** Every mutating request made with one bearer, newest last — what a spec asserts a write against. */
const callsByBearer = new Map<string, { method: string; path: string; body: unknown }[]>();

const dlqOf = (bearer: string): DlqEvent[] => {
	let list = dlqByBearer.get(bearer);
	if (!list) {
		list = [];
		dlqByBearer.set(bearer, list);
	}
	return list;
};
const callsOf = (bearer: string): { method: string; path: string; body: unknown }[] => {
	let list = callsByBearer.get(bearer);
	if (!list) {
		list = [];
		callsByBearer.set(bearer, list);
	}
	return list;
};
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

Bun.serve({
	port: MOCK_LINEAGE_PORT,
	async fetch(req: Request): Promise<Response> {
		const url = new URL(req.url);
		const bearer = (req.headers.get('authorization') ?? DEV_BEARER).replace(/^Bearer /, '');

		// ── the #83 outbox: the backlog and the replay that DRAINS it (per bearer) ──
		if (url.pathname === '/admin/dlq' && req.method === 'GET') {
			const events = dlqOf(bearer);
			return json({
				depth: events.length,
				oldest_age_seconds: 42,
				events,
				limit: Number(url.searchParams.get('limit') ?? '100'),
			});
		}
		const replay = url.pathname.match(/^\/admin\/dlq\/([^/]+)\/replay$/);
		if (replay && req.method === 'POST') {
			const runId = decodeURIComponent(replay[1]!);
			callsOf(bearer).push({ method: req.method, path: url.pathname, body: null });
			const events = dlqOf(bearer);
			const at = events.findIndex((e) => e.run_id === runId);
			if (at >= 0) events.splice(at, 1); // replayed == re-ingested + dropped from the outbox
			return json({ status: 'replayed', run_id: runId });
		}

		// ── test control plane ──
		// Seed one bearer's outbox — the events its `/admin/dlq` read returns until a replay drains them.
		if (url.pathname === '/__mock/dlq' && req.method === 'POST') {
			const body = (await req.json().catch(() => ({}))) as { bearer?: string; events?: DlqEvent[] };
			dlqByBearer.set(body.bearer ?? '', [...(body.events ?? [])]);
			callsByBearer.delete(body.bearer ?? '');
			return json({ ok: true, depth: (body.events ?? []).length });
		}
		// What one bearer's page WROTE here — the specs' proof that a command reached the plane.
		if (url.pathname === '/__mock/calls') return json({ calls: callsOf(bearer) });

		// Same status the catalog door proxy returns for an unreachable upstream — see the header comment.
		return json({ error: 'not mocked' }, 502);
	},
});
