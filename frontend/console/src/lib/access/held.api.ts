/** Everything one person or account holds, from the tuple store, which only an estate admin may read. */
import * as v from 'valibot';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import { query } from '#lib/reads.svelte.ts';
import {
	fetchAccessModel,
	fetchHop,
	fetchStoredRole,
	type StoredRole,
} from '#lib/remote/access.api.ts';
import type { Tuple } from '../access.ts';
import { subjectForms } from './model-graph.ts';
import { storeSubject } from './principal.ts';
import { MOST_NESTED } from './reach.api.ts';

export type HeldGrant = {
	tuple: Tuple;
	/** The roles that lead to it, the one they are in first. Empty for a grant of their own. */
	roles: readonly string[];
};

export type Held = {
	grants: readonly HeldGrant[];
	/** Each role they are in, directly or through another. */
	roles: ReadonlyMap<string, StoredRole>;
	/** The store holds more than was read. */
	partial: boolean;
};

const ROLE = 'role:';

/** The roles that some grants put their holder in and that are not read yet, each with one way that leads to it: two
 *  roles can both lead to a third, whose grants are held once. */
function rolesIn(
	grants: readonly HeldGrant[],
	read: ReadonlyMap<string, StoredRole>,
): Map<string, string[]> {
	const found = new Map<string, string[]>();
	for (const { tuple, roles } of grants) {
		if (tuple.relation !== 'assignee' || !tuple.object.startsWith(ROLE)) continue;
		const role = tuple.object.slice(ROLE.length);
		if (!read.has(role) && !found.has(role)) found.set(role, [...roles, role]);
	}
	return found;
}

async function readHeld(principal: string): Promise<ApiResult<Held>> {
	const model = await fetchAccessModel();
	if (!model.ok) return model;
	const { dsl } = model.data;
	/** The grants that name a holder: a person, or everyone in a role. */
	const heldBy = async (node: string, type: string, userset: string, path: readonly string[]) => {
		const hop = await fetchHop({ node, forms: subjectForms(dsl, type) });
		if (!hop.ok) return hop;
		const { tuples, truncated } = hop.data;
		return {
			ok: true as const,
			partial: truncated,
			grants: tuples
				.filter((t) => t.user === `${node}${userset}`)
				.map((tuple): HeldGrant => ({ tuple, roles: path })),
		};
	};

	const own = await heldBy(storeSubject(principal), 'user', '', []);
	if (!own.ok) return own;
	const grants = [...own.grants];
	const roles = new Map<string, StoredRole>();
	let { partial } = own;
	let next = rolesIn(own.grants, roles);
	for (let depth = 0; next.size > 0 && depth < MOST_NESTED; depth++) {
		// oxlint-disable-next-line no-await-in-loop -- the roles of one depth name those of the next
		const reads = await Promise.all(
			[...next].map(async ([role, path]) => ({
				role,
				facts: await fetchStoredRole(role),
				hop: await heldBy(`${ROLE}${role}`, 'role', '#assignee', path),
			})),
		);
		const deeper: HeldGrant[] = [];
		for (const { role, facts, hop } of reads) {
			if (!hop.ok) return hop;
			roles.set(role, facts);
			partial ||= hop.partial;
			deeper.push(...hop.grants);
		}
		grants.push(...deeper);
		next = rolesIn(deeper, roles);
	}
	return { ok: true, data: { grants, roles, partial } };
}

export const fetchHeld = query(
	v.string(),
	async (
		principal,
	): Promise<{
		held: ApiResult<Held>;
		/** The requests for the roles' names that failed, for the data layer, which looks for one that got no answer. */
		failed: readonly ApiFailure[];
	}> => {
		const held = await readHeld(principal);
		const roles = held.ok ? [...held.data.roles.values()] : [];
		return { held, failed: roles.flatMap((role) => role.failed) };
	},
);
