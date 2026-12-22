import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { principalKey } from '#lib/access/principal.ts';
import { principalWords } from './principal-names.svelte.ts';

// A project's members and roles, and the search for people. A member or assignee is a `user:<principal>` or, for a role,
// `role:<id>#assignee`; the catalog takes both back as they are.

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
				/** When the grant was made. */
				since: v.optional(v.nullable(v.string())),
			}),
		),
	}),
);

/** Someone in a role or an owner of one, and since when. */
const RoleHolderSchema = mirrors<Wire['RoleHolder']>()(
	v.object({ user: v.string(), since: v.string() }),
);
export type RoleHolder = v.InferOutput<typeof RoleHolderSchema>;

const RoleSchema = mirrors<Wire['Role']>()(
	v.object({
		id: v.string(),
		project: v.string(),
		name: v.string(),
		description: v.optional(v.nullable(v.string())),
		assignees: v.optional(v.nullable(v.array(RoleHolderSchema))),
		/** The people who may fill and empty the role. */
		owners: v.optional(v.nullable(v.array(RoleHolderSchema))),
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

/** The listing leaves out the assignees and the owners; `fetchProjectRole` answers them. */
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

/** A role with its direct assignees and its owners. */
export const fetchProjectRole = query(
	v.object({ project: v.string(), role: v.string() }),
	async ({ project, role }): Promise<ApiResult<ProjectRole>> =>
		parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}`),
			RoleSchema,
		),
);

export const roleSubject = (role: Pick<ProjectRole, 'id'>): string => `role:${role.id}#assignee`;

/** `null` when the subject is no role. */
export function roleIdOf(subject: string): string | null {
	const m = /^role:([^#]+)#assignee$/.exec(subject);
	return m?.[1] ?? null;
}

/** The catalog refuses every change that a person makes to what git declares. */
export const managedByGit = (record: { managed_by?: string | undefined }): boolean =>
	record.managed_by === 'git';

/** The first page of the people found. The catalog answers 403 to someone who may not grant anywhere. */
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

const who = (user: string): string => principalWords(principalKey(user));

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

/** Needs `can_grant_<relation>`. `user` may also be a bare principal key. */
export const grantMember = command(
	({ project, user, relation }: v.InferInput<typeof MemberChange>) => ({
		text: `Make ${who(user)} ${relation} of project ${project}`,
		principals: [principalKey(user)],
	}),
	MemberChange,
	(change) => changeMember('PUT', change),
);

/** Needs `can_grant_<relation>`. The catalog refuses to remove the project's last admin. */
export const revokeMember = command(
	({ project, user, relation }: v.InferInput<typeof MemberChange>) => ({
		text: `Remove ${who(user)} as ${relation} of project ${project}`,
		principals: [principalKey(user)],
	}),
	MemberChange,
	(change) => changeMember('DELETE', change),
);

/** The longest description of a role, in characters. */
export const ROLE_DESCRIPTION_MAX = 1024;

const RoleCreate = v.object({
	project: v.string(),
	name: v.pipe(v.string(), v.trim(), v.minLength(1), v.maxLength(255)),
	description: v.optional(v.pipe(v.string(), v.maxLength(ROLE_DESCRIPTION_MAX))),
});

/** Needs `can_create_role` on the project. */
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

/** Also revokes every grant made to the role. */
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

/** Needs `can_update` on the role. `null` leaves the role without a description. */
export const describeRole = command(
	({ project, name }) => `Change the description of role ${name} of project ${project}`,
	v.object({
		...RoleTarget.entries,
		description: v.nullable(v.pipe(v.string(), v.maxLength(ROLE_DESCRIPTION_MAX))),
	}),
	async ({ project, role, description }): Promise<ApiResult<ProjectRole>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}/description`, {
				method: 'PUT',
				body: JSON.stringify({ description }),
			}),
			RoleSchema,
		);
		if (result.ok) void fetchProjectRoles(project).refresh();
		return result;
	},
);

const RolePerson = v.object({ ...RoleTarget.entries, user: v.string() });

async function changeRolePeople(
	door: 'assignees' | 'owners',
	method: 'PUT' | 'DELETE',
	{ project, role, user }: v.InferOutput<typeof RolePerson>,
): Promise<ApiResult<ProjectRole>> {
	const result = parsed(
		await catalogJSON(`/management/v1/projects/${enc(project)}/roles/${enc(role)}/${door}`, {
			method,
			body: JSON.stringify({ user }),
		}),
		RoleSchema,
	);
	if (result.ok) void fetchProjectRole({ project, role }).refresh();
	return result;
}

/** Needs `can_manage_assignees` on the role. `user` may be another role of the project. */
export const assignRole = command(
	({ name, user }: v.InferInput<typeof RolePerson>) => ({
		text: `Add ${who(user)} to role ${name}`,
		principals: [principalKey(user)],
	}),
	RolePerson,
	(change) => changeRolePeople('assignees', 'PUT', change),
);

/** Needs `can_manage_assignees` on the role. */
export const unassignRole = command(
	({ name, user }: v.InferInput<typeof RolePerson>) => ({
		text: `Remove ${who(user)} from role ${name}`,
		principals: [principalKey(user)],
	}),
	RolePerson,
	(change) => changeRolePeople('assignees', 'DELETE', change),
);

/** Needs `can_manage_owners` on the role. `user` must be a person, and not the caller. */
export const addRoleOwner = command(
	({ name, user }: v.InferInput<typeof RolePerson>) => ({
		text: `Make ${who(user)} an owner of role ${name}`,
		principals: [principalKey(user)],
	}),
	RolePerson,
	(change) => changeRolePeople('owners', 'PUT', change),
);

/** Needs `can_manage_owners` on the role. */
export const removeRoleOwner = command(
	({ name, user }: v.InferInput<typeof RolePerson>) => ({
		text: `Remove ${who(user)} as an owner of role ${name}`,
		principals: [principalKey(user)],
	}),
	RolePerson,
	(change) => changeRolePeople('owners', 'DELETE', change),
);
