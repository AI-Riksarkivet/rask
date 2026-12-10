import { query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';

// A project's people as the catalog answers them: its members (`GET /management/v1/projects/{id}/members`)
// and its roles (`GET /management/v1/projects/{id}/roles`, and one role with its assignees at
// `/roles/{role_id}`). Each subject is the FGA user string the catalog stores (`user:<principal>`, or
// `role:<id>#assignee` for a role), which the access doors take back verbatim.

type Wire = components['schemas'];

const enc = encodeURIComponent;

const RUNGS = ['admin', 'member'] as const;
const MANAGED_BY = ['git', 'self'] as const;

const MemberListSchema = mirrors<Wire['MemberList']>()(
	v.object({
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
	}),
);

const RoleListSchema = mirrors<Wire['RoleList']>()(v.object({ roles: v.array(RoleSchema) }));

export type ProjectMember = v.InferOutput<typeof MemberListSchema>['members'][number];
export type ProjectRole = v.InferOutput<typeof RoleSchema>;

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
