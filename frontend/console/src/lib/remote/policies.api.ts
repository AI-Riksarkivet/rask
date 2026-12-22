import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import {
	PolicyDeleteSchema,
	PolicyResponseSchema,
	PolicySetSchema,
	ProjectPoliciesSchema,
	type Policy,
	type ProjectPolicies,
	type PolicyDelete,
} from '#lib/policies.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';

// The maintenance policies of a project and of the namespaces and tables in it. All need `can_administer` on the
// project.

const enc = encodeURIComponent;

export const fetchProjectPolicies = query(
	v.string(),
	async (project): Promise<ApiResult<ProjectPolicies>> =>
		parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/policies`),
			ProjectPoliciesSchema,
		),
);

/** Sets the policy for every table of the project's warehouses, later ones included, that has none of its own and none
 *  on a namespace. The catalog answers 400 when the project has no active warehouse. */
export const setProjectPolicy = command(
	({ project }) => `Set the maintenance policy of project ${project}`,
	v.object({ project: v.string(), policy: PolicySetSchema }),
	async ({ project, policy }): Promise<ApiResult<Policy>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/project/${enc(project)}/policy/set`, {
				method: 'POST',
				body: JSON.stringify(policy),
			}),
			PolicyResponseSchema,
		);
		if (result.ok) void fetchProjectPolicies(project).refresh();
		return result;
	},
);

/** The project falls back to the estate's defaults; the policies of its tables and namespaces stay. */
export const deleteProjectPolicy = command(
	(project) => `Remove the maintenance policy of project ${project}`,
	v.string(),
	async (project): Promise<ApiResult<PolicyDelete>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/project/${enc(project)}/policy/delete`, { method: 'POST' }),
			PolicyDeleteSchema,
		);
		if (result.ok) void fetchProjectPolicies(project).refresh();
		return result;
	},
);
