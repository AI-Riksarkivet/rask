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
import { refusalReason } from '../access/levels.ts';
import { storeSubject } from '../access/principal.ts';
import { timeBoxLabel } from '../access/time-box.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { fetchProjectRoles } from './people.api.ts';
import { principalWords } from './principal-names.svelte.ts';

type Wire = components['schemas'];

// The reads and writes of the Users & roles page. Only an estate admin may call them.

/** At 100 tuples a page, one read stops at 4000 tuples. */
const MAX_GRAPH_PAGES = 40;

const TupleInputSchema = v.object({
	user: v.string(),
	relation: v.string(),
	object: v.string(),
	/** Left out for a permanent grant. */
	condition: v.optional(v.nullable(TupleConditionSchema)),
	/** The current name of `object`, for the activity log. It is not sent: the catalog refuses an unknown field. */
	name: v.optional(v.nullable(v.string())),
});
type TupleInput = v.InferOutput<typeof TupleInputSchema>;

const wire = ({ name: _name, ...tuple }: TupleInput) => tuple;

/** Every tuple the filter matches; `truncated` when it stopped after `MAX_GRAPH_PAGES`. */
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

/** The tuples on a node, and those that name it as their user. `forms` lists the ways a tuple may name it, each with
 *  the object types that allow it, because OpenFGA reads by user only together with an object type. */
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

export const fetchObjectTuples = query(v.string(), async (object) => everyTuple({ object }));

type RoleName = { ok: true; project: string; name: string } | { ok: false; reason: string };

/** A role's project and name, which its id does not tell, or why either cannot be read. */
export const fetchRoleName = query(v.string(), async (role): Promise<RoleName> => {
	const stored = await everyTuple({ object: `role:${role}` });
	if (!stored.ok) return { ok: false, reason: refusalReason(stored.status, stored.detail) };
	const owner = stored.data.tuples.find((t) => t.relation === 'project')?.user;
	if (!owner?.startsWith('project:'))
		return { ok: false, reason: 'no project is recorded for it, so it may be deleted' };
	const project = owner.slice('project:'.length);
	const roles = await fetchProjectRoles(project);
	if (!roles.ok) return { ok: false, reason: refusalReason(roles.status, roles.detail) };
	const name = roles.data.find((r) => r.id === role)?.name;
	return name === undefined
		? { ok: false, reason: `project ${project} lists no such role` }
		: { ok: true, project, name };
});

const PrincipalDeletedSchema = mirrors<Wire['PrincipalDeleted']>()(
	v.object({ revoked: v.number(), record: v.object({ principal: v.string() }) }),
);

/** Revokes every grant that names the principal and records the removal. The catalog refuses the last administrator of
 *  a project, a principal git declares and the caller. A call that fails midway leaves some grants revoked. */
export const offboardPrincipal = command(
	(principal: string) => ({
		text: `Take all access away from ${principalWords(principal)}`,
		principals: [principal],
	}),
	v.string(),
	async (principal): Promise<ApiResult<v.InferOutput<typeof PrincipalDeletedSchema>>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/access/principals/${encodeURIComponent(principal)}`, {
				method: 'DELETE',
			}),
			PrincipalDeletedSchema,
		);
		const subject = storeSubject(principal);
		fetchHop.refreshEveryRead(({ node }) => node === subject);
		return result;
	},
);

export const writeTuple = command(
	(tuple) => {
		// The condition's parameter types, in the model, tell which value is the time limit.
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

/** `context` holds the values that a condition needs, such as `current_time`. An empty one is not sent, because OpenFGA
 *  then fails on any condition it meets. */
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

export const fetchAccessModel = query(async (): Promise<ApiResult<AccessModel>> =>
	parsed(await catalogJSON('/management/v1/access/model'), AccessModelSchema),
);

/** `null` when nobody is signed in or the catalog did not answer. */
export const accessMe = query(async (): Promise<Me | null> => {
	return fetchMe({ catalogUrl: CATALOG_API, accessToken: currentBearer() });
});

/** The objects of a type on which the user holds the relation, inherited ones included. */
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

/** Who holds the relation on an object, by inheritance too. */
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

/** The tree of relations and tuples that give the relation on an object. */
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

/** Answers a check as if the proposed tuples were written. Writes nothing. */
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
