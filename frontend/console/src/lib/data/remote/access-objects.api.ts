import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import {
	AccessCheckSchema,
	AccessGrantSchema,
	AccessGraphSchema,
	AccessListSchema,
	ManagedAccessSchema,
	MyPermissionsSchema,
	ScopedGrantPageSchema,
	ACCESS_SEGMENT,
	type AccessCheck,
	type AccessGrant,
	type AccessGraph,
	type AccessList,
	type GrantKind,
	type ManagedAccess,
	type MyPermissions,
	type ScopedGrantPage,
} from '../namespace';

import { catalogJSON, parsed } from '#lib/doors.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { principalKey } from '#lib/access/principal.ts';
import { principalWords } from '#lib/remote/principal-names.svelte.ts';

// The access doors of one table, namespace, warehouse or project. The estate-wide tuple doors are in
// `#lib/remote/access.api.ts`.

const enc = encodeURIComponent;

const GRANT_KINDS = [
	'table',
	'namespace',
	'warehouse',
	'project',
] as const satisfies readonly GrantKind[];

/** The kinds with `managed-access/describe`. */
const MANAGED_KINDS = ['namespace', 'warehouse'] as const satisfies readonly GrantKind[];

const ManagedTargetSchema = v.object({
	kind: v.picklist(MANAGED_KINDS),
	id: v.string(),
});

const GrantTargetSchema = v.object({
	kind: v.picklist(GRANT_KINDS),
	id: v.string(),
});

const GrantSubjectSchema = v.object({
	kind: v.picklist(GRANT_KINDS),
	id: v.string(),
	user: v.string(),
	relation: v.string(),
});

const accessPath = (kind: GrantKind, id: string, door: string): string =>
	`/management/v1/${ACCESS_SEGMENT[kind]}/${enc(id)}/access/${door}`;

/** Whether owners may grant in this container. Whoever may read the container may ask, so a page can say why a
 *  grant control is missing. */
export const fetchManagedAccess = query(
	ManagedTargetSchema,
	async ({ kind, id }): Promise<ApiResult<ManagedAccess>> =>
		parsed(
			await catalogJSON(`/management/v1/${kind}/${enc(id)}/managed-access/describe`, {
				method: 'POST',
			}),
			ManagedAccessSchema,
		),
);

/** What the signed-in caller may do on this object. Needs only `can_get_metadata`. */
export const fetchMyPermissions = query(
	GrantTargetSchema,
	async ({ kind, id }): Promise<ApiResult<MyPermissions>> =>
		parsed(
			await catalogJSON(accessPath(kind, id, 'my-permissions'), { method: 'POST' }),
			MyPermissionsSchema,
		),
);

/** The kinds with `access/declared`. */
const DECLARED_KINDS = [
	'namespace',
	'warehouse',
	'project',
] as const satisfies readonly GrantKind[];

const DeclaredSchema = mirrors<components['schemas']['DeclaredGrantList']>()(
	v.object({
		grants: v.array(v.object({ grantee: v.string(), relation: v.string() })),
	}),
);

export type DeclaredGrant = v.InferOutput<typeof DeclaredSchema>['grants'][number];

/** The grants git declares on the object. A caller who may not read the object's assignments is refused, and the
 *  page then cannot tell a declared grant from another. */
export const fetchDeclaredGrants = query(
	v.object({ kind: v.picklist(DECLARED_KINDS), id: v.string() }),
	async ({ kind, id }): Promise<ApiResult<DeclaredGrant[]>> => {
		const result = parsed(await catalogJSON(accessPath(kind, id, 'declared')), DeclaredSchema);
		return result.ok ? { ok: true, data: result.data.grants } : result;
	},
);

export const hasDeclaredGrants = (kind: GrantKind): kind is (typeof DECLARED_KINDS)[number] =>
	(DECLARED_KINDS as readonly GrantKind[]).includes(kind);

/** Who may do each `can_*` action on the object, inherited access included. Needs `can_review_access` on a table
 *  or namespace, `can_read_assignments` on a warehouse or project. */
export const fetchAccess = query(
	GrantTargetSchema,
	async ({ kind, id }): Promise<ApiResult<AccessList>> =>
		parsed(await catalogJSON(accessPath(kind, id, 'list'), { method: 'POST' }), AccessListSchema),
);

/** Whether `user` holds `relation` on the object. Needs what `fetchAccess` needs, since asking discloses what
 *  that lists. */
export const checkAccess = query(
	GrantSubjectSchema,
	async ({ kind, id, user, relation }): Promise<ApiResult<AccessCheck>> =>
		parsed(
			await catalogJSON(accessPath(kind, id, 'check'), {
				method: 'POST',
				body: JSON.stringify({ user, relation }),
			}),
			AccessCheckSchema,
		),
);

/** The object's own tuples: the grants held directly on it, and the edge to its container. Needs what
 *  `fetchAccess` needs. */
export const fetchAccessGraph = query(
	GrantTargetSchema,
	async ({ kind, id }): Promise<ApiResult<AccessGraph>> =>
		parsed(await catalogJSON(accessPath(kind, id, 'graph'), { method: 'POST' }), AccessGraphSchema),
);

/** How many grants one page of the listing asks for. */
const GRANTS_PAGE = 100;

/** The grants made on a warehouse or a namespace and on everything in it, those on dropped objects that can
 *  still be restored included. Needs `can_read_assignments` on a warehouse, `can_review_access` on a namespace. A
 *  namespace's answer leaves out a dropped object the caller may not review. */
export const fetchScopedGrants = query(
	v.object({
		kind: v.picklist(MANAGED_KINDS),
		id: v.string(),
		pageToken: v.optional(v.string()),
	}),
	async ({ kind, id, pageToken }): Promise<ApiResult<ScopedGrantPage>> => {
		const q = new URLSearchParams({ limit: String(GRANTS_PAGE) });
		if (pageToken !== undefined) q.set('page_token', pageToken);
		const collection = kind === 'warehouse' ? 'warehouses' : 'namespace';
		return parsed(
			await catalogJSON(`/management/v1/${collection}/${enc(id)}/grants?${q}`),
			ScopedGrantPageSchema,
		);
	},
);

/** Grants the rung `relation`. `user` is a principal key or a userset (`role:…#assignee`); the catalog refuses a
 *  bare name. */
export const grantAccess = command(
	({ kind, id, user, relation }) => ({
		text: `Grant ${relation} on ${kind} ${id} to ${principalWords(principalKey(user))}`,
		principals: [principalKey(user)],
	}),
	GrantSubjectSchema,
	async ({ kind, id, user, relation }): Promise<ApiResult<AccessGrant>> => {
		const result = parsed(
			await catalogJSON(accessPath(kind, id, 'grant'), {
				method: 'POST',
				body: JSON.stringify({ user, relation }),
			}),
			AccessGrantSchema,
		);
		if (result.ok) {
			void fetchAccess({ kind, id }).refresh();
			void fetchAccessGraph({ kind, id }).refresh();
		}
		return result;
	},
);

/** Needs `can_revoke_grant`, whatever the rung. `uuid` names a dropped table or namespace, whose grants come back
 *  with it when it is restored. */
export const revokeAccess = command(
	({ kind, id, user, relation }) => ({
		text: `Revoke ${relation} on ${kind} ${id} from ${principalWords(principalKey(user))}`,
		principals: [principalKey(user)],
	}),
	v.object({ ...GrantSubjectSchema.entries, uuid: v.optional(v.string()) }),
	async ({ kind, id, user, relation, uuid }): Promise<ApiResult<AccessGrant>> => {
		const at = uuid === undefined ? '' : `?uuid=${enc(uuid)}`;
		const result = parsed(
			await catalogJSON(`${accessPath(kind, id, 'revoke')}${at}`, {
				method: 'POST',
				body: JSON.stringify({ user, relation }),
			}),
			AccessGrantSchema,
		);
		if (result.ok) {
			void fetchAccess({ kind, id }).refresh();
			void fetchAccessGraph({ kind, id }).refresh();
		}
		return result;
	},
);
