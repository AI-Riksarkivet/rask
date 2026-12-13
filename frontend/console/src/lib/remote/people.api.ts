import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { principalKey } from '#lib/access/principal.ts';
import { principalWords } from './principal-names.svelte.ts';

// A project's people as the catalog answers them: its members (`GET /management/v1/projects/{id}/members`)
// and its roles (`GET /management/v1/projects/{id}/roles`, and one role with its assignees at
// `/roles/{role_id}`). Each subject is the FGA user string the catalog stores (`user:<principal>`, or
// `role:<id>#assignee` for a role), which the access doors take back verbatim. Beside them the writes
// the Members and Roles pages make through the same doors (a rung granted and revoked, a role created,
// filled, emptied and ended), and the principal directory a granter searches
// (`principals/search`).

type Wire = components['schemas'];

const enc = encodeURIComponent;

const RUNGS = ['admin', 'member'] as const;
const MANAGED_BY = ['git', 'self'] as const;

const MemberListSchema = mirrors<Wire['MemberList']>()(
	v.object({
		grantable: v.optional(v.array(v.picklist(RUNGS))),
		members: v.array(
			v.object({
				user: v.string(),
				relation: v.picklist(RUNGS),
				managed_by: v.picklist(MANAGED_BY),
			}),
		),
	}),
);

const RoleSchema = mirrors<Wire['Role']>()(
	v.object({
		id: v.string(),
		project: v.string(),
		name: v.string(),
		description: v.optional(v.nullable(v.string())),
		assignees: v.optional(v.nullable(v.array(v.string()))),
		managed_by: v.optional(v.picklist(MANAGED_BY)),
	}),
);

const RoleListSchema = mirrors<Wire['RoleList']>()(v.object({ roles: v.array(RoleSchema) }));

const RoleDeletedSchema = mirrors<Wire['RoleDeleted']>()(
	v.object({ role: v.object({ id: v.string() }), tuples_revoked: v.number() }),
);

const PrincipalPageSchema = mirrors<Wire['PrincipalSearchPage']>()(
	v.object({
		principals: v.array(
			v.object({
				principal: v.string(),
				display_name: v.optional(v.nullable(v.string())),
				email: v.optional(v.nullable(v.string())),
				kind: v.picklist(['person', 'machine']),
			}),
		),
		page_token: v.optional(v.nullable(v.string())),
	}),
);

export type ProjectMember = v.InferOutput<typeof MemberListSchema>['members'][number];
export type ProjectRole = v.InferOutput<typeof RoleSchema>;
export type FoundPrincipal = v.InferOutput<typeof PrincipalPageSchema>['principals'][number];
export type Rung = (typeof RUNGS)[number];
export { RUNGS };

/** The project's members, each with the tenancy rung it holds. */
export const fetchProjectMembers = query(
	v.string(),
	async (project): Promise<ApiResult<ProjectMember[]>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/members`),
			MemberListSchema,
		);
		return result.ok ? { ok: true, data: result.data.members } : result;
	},
);

/** The project's roles, without their assignees (a listing leaves them out). */
export const fetchProjectRoles = query(
	v.string(),
	async (project): Promise<ApiResult<ProjectRole[]>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles`),
			RoleListSchema,
		);
		return result.ok ? { ok: true, data: result.data.roles } : result;
	},
);

/** One role with its direct assignees: the hop from a role to who holds it. */
export const fetchProjectRole = query(
	v.object({ project: v.string(), role: v.string() }),
	async ({ project, role }): Promise<ApiResult<ProjectRole>> =>
		parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}`),
			RoleSchema,
		),
);

/** The FGA user string that names a role's assignees, which a check and a grant take. */
export const roleSubject = (role: Pick<ProjectRole, 'id'>): string => `role:${role.id}#assignee`;

/** The role id a `role:<id>#assignee` subject names, or `null` for any other subject. */
export function roleIdOf(subject: string): string | null {
	const m = /^role:([^#]+)#assignee$/.exec(subject);
	return m?.[1] ?? null;
}

/** Whether git declares a member or a role: its doors refuse anyone but the declaring identity, so a
 *  page offers no write on it. */
export const managedByGit = (record: { managed_by?: string | undefined }): boolean =>
	record.managed_by === 'git';

/** The first page of principals the search text finds: a granter's directory (`can_administer_authz`,
 *  a project's `can_revoke_grant`, or `can_grant_describer` somewhere); anyone else is refused 403. */
export const searchPrincipals = query(
	v.pipe(v.string(), v.minLength(1), v.maxLength(512)),
	async (search): Promise<ApiResult<FoundPrincipal[]>> => {
		const result = parsed(
			await catalogJSON('/management/v1/principals/search', {
				method: 'POST',
				body: JSON.stringify({ search, limit: 20 }),
			}),
			PrincipalPageSchema,
		);
		return result.ok ? { ok: true, data: result.data.principals } : result;
	},
);

const MemberChange = v.object({
	project: v.string(),
	user: v.string(),
	relation: v.picklist(RUNGS),
});

/** A principal's name for the activity log, from the user string a door takes. */
const who = (user: string): string => principalWords(principalKey(user));

/** A members write: one rung granted or revoked, the listing re-read in the same flight. */
async function changeMember(
	method: 'PUT' | 'DELETE',
	{ project, user, relation }: v.InferOutput<typeof MemberChange>,
): Promise<ApiResult<ProjectMember[]>> {
	const result = parsed(
		await catalogJSON(`/management/v1/projects/${enc(project)}/members`, {
			method,
			body: JSON.stringify({ user, relation }),
		}),
		MemberListSchema,
	);
	if (result.ok) void fetchProjectMembers(project).refresh();
	return result.ok ? { ok: true, data: result.data.members } : result;
}

/** Grant a tenancy rung (`can_grant_<rung>`): a principal key, a stored `user:<id>`, or a role's userset. */
export const grantMember = command(
	({ project, user, relation }: v.InferInput<typeof MemberChange>) => ({
		text: `Make ${who(user)} ${relation} of project ${project}`,
		principals: [principalKey(user)],
	}),
	MemberChange,
	(change) => changeMember('PUT', change),
);

/** Revoke a tenancy rung, gated as granting it; the catalog refuses the project's last admin. */
export const revokeMember = command(
	({ project, user, relation }: v.InferInput<typeof MemberChange>) => ({
		text: `Remove ${who(user)} as ${relation} of project ${project}`,
		principals: [principalKey(user)],
	}),
	MemberChange,
	(change) => changeMember('DELETE', change),
);

const RoleCreate = v.object({
	project: v.string(),
	name: v.pipe(v.string(), v.trim(), v.minLength(1), v.maxLength(255)),
	description: v.optional(v.pipe(v.string(), v.maxLength(1024))),
});

/** Mint a role in the project (`can_create_role`); it starts with no assignee. */
export const createRole = command(
	({ project, name }: v.InferInput<typeof RoleCreate>) =>
		`Create role ${name} in project ${project}`,
	RoleCreate,
	async ({ project, name, description }): Promise<ApiResult<ProjectRole>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles`, {
				method: 'POST',
				body: JSON.stringify(description ? { name, description } : { name }),
			}),
			RoleSchema,
		);
		if (result.ok) void fetchProjectRoles(project).refresh();
		return result;
	},
);

const RoleTarget = v.object({ project: v.string(), role: v.string(), name: v.string() });

/** End a role: every tuple on it and naming it, and its row (the project's security admin). */
export const deleteRole = command(
	({ project, name }: v.InferInput<typeof RoleTarget>) =>
		`Delete role ${name} of project ${project}`,
	RoleTarget,
	async ({ project, role }): Promise<ApiResult<v.InferOutput<typeof RoleDeletedSchema>>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}`, {
				method: 'DELETE',
			}),
			RoleDeletedSchema,
		);
		if (result.ok) void fetchProjectRoles(project).refresh();
		return result;
	},
);

const Assignee = v.object({ ...RoleTarget.entries, user: v.string() });

/** One assignment written or removed, the role re-read in the same flight. */
async function changeAssignee(
	method: 'PUT' | 'DELETE',
	{ project, role, user }: v.InferOutput<typeof Assignee>,
): Promise<ApiResult<ProjectRole>> {
	const result = parsed(
		await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}/assignees`, {
			method,
			body: JSON.stringify({ user }),
		}),
		RoleSchema,
	);
	if (result.ok) void fetchProjectRole({ project, role }).refresh();
	return result;
}

/** Assign a principal, or another role of the project, to the role (`can_manage_assignees`). */
export const assignRole = command(
	({ name, user }: v.InferInput<typeof Assignee>) => ({
		text: `Add ${who(user)} to role ${name}`,
		principals: [principalKey(user)],
	}),
	Assignee,
	(change) => changeAssignee('PUT', change),
);

/** Remove one assignee from the role, gated as an assignment is. */
export const unassignRole = command(
	({ name, user }: v.InferInput<typeof Assignee>) => ({
		text: `Remove ${who(user)} from role ${name}`,
		principals: [principalKey(user)],
	}),
	Assignee,
	(change) => changeAssignee('DELETE', change),
);
