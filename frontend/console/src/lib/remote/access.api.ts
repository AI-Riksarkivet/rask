import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import { fetchMe, type Me } from '#lib/api/index.ts';
import { currentBearer, type ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import {
	AccessModelSchema,
	AccessTupleSchema,
	CheckVerdictSchema,
	ExpandResultSchema,
	ListObjectsResultSchema,
	ListUsersResultSchema,
	SimulateResultSchema,
	namedObject,
	TupleConditionSchema,
	TuplesPageSchema,
	type AccessModel,
	type AccessTuple,
	type CheckVerdict,
	type ExpandResult,
	type ListObjectsResult,
	type ListUsersResult,
	type SimulateResult,
	type Tuple,
} from '../access';
import { timeBoxLabel } from '../access/time-box.ts';

// The FGA workbench's data plane, declared with `#lib/reads.svelte.ts`'s `query`/`command`. The functions
// run in the browser, reach the catalog same-origin with the signed-in session's bearer, and PARSE at
// the wire boundary in this module, so a contract drift is an `{ok:false}` the component renders
// honestly, never a cast.
//
// Results are the shared `ApiResult<T>` union rather than thrown `error()`s: the explorer renders DIFFERENT states off the
// status (401/403 → "estate-admin only", else the detail), and a discriminated union keeps that an
// exhaustive branch instead of exception control flow.
//
// ONE write door, not two: `writeTuple` is what both the workbench's Grant dialog and the
// project-creation flow's initial-admin grant go through, so a tuple minted by either is validated,
// audited and control-event-emitting identically.
//
// The wire contracts live in `../access`, beside the other access types the components import.

/** Page ceiling of one read: 40 × 100 = 4000 tuples — past that the graph is unreadable and the honest
 *  answer is `truncated: true`, never silent clipping. */
const MAX_GRAPH_PAGES = 40;

/** What a CALLER supplies to write/delete/simulate.
 *
 *  `condition` is optional here but always stated on a read-back `Tuple`, and that asymmetry is
 *  deliberate: a tuple READ from the store must say whether it is conditional (`null` is a real
 *  answer — "permanent"), while a caller writing a permanent grant should not have to say
 *  `condition: null` to mean "no". */
const TupleInputSchema = v.object({
	user: v.string(),
	relation: v.string(),
	object: v.string(),
	condition: v.optional(v.nullable(TupleConditionSchema)),
	/** The name `object` holds now, for the activity log alone: the catalog holds a table or namespace by its uuid
	 *  object and refuses a field its tuple does not define, so this never reaches the wire. */
	name: v.optional(v.nullable(v.string())),
});
type TupleInput = v.InferOutput<typeof TupleInputSchema>;

/** The tuple the catalog's door takes: everything but the display name. */
const wire = ({ name: _name, ...tuple }: TupleInput) => tuple;

/** Every tuple the filter matches, page by page to the store's last, or to `MAX_GRAPH_PAGES` (`truncated`). One page
 *  is never the whole answer: the door pages, so a reader that stopped at the first would show part of an object's
 *  grants as all of them. */
export async function everyTuple(filter: {
	object?: string;
	user?: string;
	objectType?: string;
}): Promise<ApiResult<{ tuples: Tuple[]; truncated: boolean }>> {
	const tuples: Tuple[] = [];
	let continuation: string | null = null;
	for (let page = 0; page < MAX_GRAPH_PAGES; page++) {
		const q = new URLSearchParams({ page_size: '100' });
		if (filter.object) q.set('object', filter.object);
		if (filter.user) q.set('user', filter.user);
		if (filter.objectType) q.set('object_type', filter.objectType);
		if (continuation) q.set('continuation', continuation);
		const result = parsed(await catalogJSON(`/management/v1/access/tuples?${q}`), TuplesPageSchema);
		if (!result.ok) return result;
		tuples.push(...result.data.tuples);
		continuation = result.data.continuation;
		if (!continuation) return { ok: true, data: { tuples, truncated: false } };
	}
	return { ok: true, data: { tuples, truncated: true } };
}

/**
 * One node's first hop: every tuple stored ON it (`object`), and every tuple naming it as the subject, in
 * each form the model lets a tuple name it (`user`, `role:x#assignee`) on each object type that admits
 * that form (`user` with `object_type`, as OpenFGA's Read takes it). The Users & roles graph starts from
 * one node and expands each on demand through this, so it never reads the whole store.
 */
export const fetchHop = query(
	v.object({
		node: v.string(),
		forms: v.array(
			v.object({ relation: v.nullable(v.string()), objectTypes: v.array(v.string()) }),
		),
	}),
	async ({ node, forms }): Promise<ApiResult<{ tuples: Tuple[]; truncated: boolean }>> => {
		const reads = [
			everyTuple({ object: node }),
			...forms.flatMap(({ relation, objectTypes }) =>
				objectTypes.map((objectType) =>
					everyTuple({ user: relation ? `${node}#${relation}` : node, objectType }),
				),
			),
		];
		const answers = await Promise.all(reads);
		const failed = answers.find((a) => !a.ok);
		if (failed && !failed.ok) return failed;
		const seen = new Set<string>();
		const tuples: Tuple[] = [];
		let truncated = false;
		for (const answer of answers) {
			if (!answer.ok) continue;
			truncated ||= answer.data.truncated;
			for (const t of answer.data.tuples) {
				const key = `${t.user}|${t.relation}|${t.object}`;
				if (seen.has(key)) continue;
				seen.add(key);
				tuples.push(t);
			}
		}
		return { ok: true, data: { tuples, truncated } };
	},
);

/** Every tuple stored on one object — the Inspector's per-node read. */
export const fetchObjectTuples = query(v.string(), async (object) => everyTuple({ object }));

/** Grant: write one raw tuple. Estate-admin gated by the catalog; on success the object's own tuples
 *  are read again in the SAME flight (single-flight mutation), so the inspector that issued the grant
 *  never renders tuples it just changed; the graph re-reads its hops on the control cursor the grant
 *  moves. The project-creation flow writes through this same command. */
export const writeTuple = command(
	(tuple) => {
		// The model the grant dialog was built from is read already; its parameter types say which
		// value is the window.
		const model = fetchAccessModel().current;
		const box = model?.ok ? timeBoxLabel(tuple.condition, model.data.conditions) : null;
		return `Grant ${tuple.relation} on ${namedObject(tuple.object, tuple.name)} to ${tuple.user}${box ? `, time-boxed ${box}` : ''}`;
	},
	TupleInputSchema,
	async (tuple): Promise<ApiResult<AccessTuple>> => {
		const result = parsed(
			await catalogJSON('/management/v1/access/tuples', {
				method: 'POST',
				body: JSON.stringify(wire(tuple)),
			}),
			AccessTupleSchema,
		);
		if (result.ok) void fetchObjectTuples(tuple.object).refresh();
		return result;
	},
);

/** Revoke: delete one raw tuple (the tuple IS the identity — same body as the write). */
export const deleteTuple = command(
	(tuple) =>
		`Revoke ${tuple.relation} on ${namedObject(tuple.object, tuple.name)} from ${tuple.user}`,
	TupleInputSchema,
	async (tuple): Promise<ApiResult<AccessTuple>> => {
		const result = parsed(
			await catalogJSON('/management/v1/access/tuples', {
				method: 'DELETE',
				body: JSON.stringify(wire(tuple)),
			}),
			AccessTupleSchema,
		);
		if (result.ok) void fetchObjectTuples(tuple.object).refresh();
		return result;
	},
);

/** A live OpenFGA Check. `context` supplies the operands a CONDITION evaluates against
 *  (`current_time`); an EMPTY context is omitted entirely — OpenFGA reads `{}` as "no operands",
 *  which ERRORS any CEL expression on the path instead of evaluating it. */
export const checkAccess = query(
	v.object({
		user: v.string(),
		relation: v.string(),
		object: v.string(),
		context: v.optional(v.record(v.string(), v.unknown())),
	}),
	async ({ context, ...tuple }): Promise<ApiResult<CheckVerdict>> =>
		parsed(
			await catalogJSON('/management/v1/access/check', {
				method: 'POST',
				body: JSON.stringify(
					context && Object.keys(context).length ? { ...tuple, context } : tuple,
				),
			}),
			CheckVerdictSchema,
		),
);

/** The authorization model (read-only — model changes are code migrations). */
export const fetchAccessModel = query(async (): Promise<ApiResult<AccessModel>> =>
	parsed(await catalogJSON('/management/v1/access/model'), AccessModelSchema),
);

/** The catalog registry (`<ns>$<table>` ids) — one-click graph seeds. */
/** The signed-in identity — what the tuple store actually keys on. Fail-soft to `null` (no session,
 *  catalog down): the "me" chip simply does not render, exactly like the shell's own use of fetchMe. */
export const accessMe = query(async (): Promise<Me | null> => {
	return fetchMe({ catalogUrl: CATALOG_API, accessToken: currentBearer() });
});

/** "What can this subject reach?" — every `type` object the subject holds `relation` on. */
export const listObjects = query(
	v.object({ user: v.string(), relation: v.string(), type: v.string() }),
	async (body): Promise<ApiResult<ListObjectsResult>> =>
		parsed(
			await catalogJSON('/management/v1/access/list-objects', {
				method: 'POST',
				body: JSON.stringify(body),
			}),
			ListObjectsResultSchema,
		),
);

/** "Who can do this?" — the effective subject set on one object. */
export const listUsers = query(
	v.object({
		object: v.string(),
		relation: v.string(),
		userType: v.optional(v.string()),
		userRelation: v.optional(v.nullable(v.string())),
	}),
	async (body): Promise<ApiResult<ListUsersResult>> =>
		parsed(
			await catalogJSON('/management/v1/access/list-users', {
				method: 'POST',
				body: JSON.stringify({
					object: body.object,
					relation: body.relation,
					user_type: body.userType ?? 'user',
					user_relation: body.userRelation ?? null,
				}),
			}),
			ListUsersResultSchema,
		),
);

/** "Why does this resolve?" — the derivation tree, followed server-side to `depth`. */
export const expand = query(
	v.object({ object: v.string(), relation: v.string(), depth: v.optional(v.number()) }),
	async (body): Promise<ApiResult<ExpandResult>> =>
		parsed(
			await catalogJSON('/management/v1/access/expand', {
				method: 'POST',
				body: JSON.stringify({
					object: body.object,
					relation: body.relation,
					depth: body.depth ?? 1,
				}),
			}),
			ExpandResultSchema,
		),
);

/** Assert before you grant: does the proposed tuple change the answer? Writes nothing. */
export const simulate = query(
	v.object({
		user: v.string(),
		relation: v.string(),
		object: v.string(),
		hypothetical: v.array(TupleInputSchema),
	}),
	async (body): Promise<ApiResult<SimulateResult>> =>
		parsed(
			await catalogJSON('/management/v1/access/simulate', {
				method: 'POST',
				body: JSON.stringify(body),
			}),
			SimulateResultSchema,
		),
);
