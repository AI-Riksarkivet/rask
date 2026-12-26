import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { ProtectionSchema, type Protection } from '#lib/data/protection.svelte.ts';
import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import type { ProjectSummary } from '../catalog';

// The reads and writes of projects.

type Wire = components['schemas'];

const enc = encodeURIComponent;

const DeleteProjectSchema = mirrors<Wire['DeleteProjectResponse']>()(
	v.object({
		project: v.string(),
		tuples_revoked: v.number(),
	}),
);

const ProjectSchema = mirrors<Wire['ProjectResponse']>()(
	v.object({
		project: v.string(),
		warehouses: v.array(
			v.object({
				id: v.string(),
				bucket: v.string(),
				status: v.picklist(['active', 'deactivated']),
			}),
		),
		/** `null` where the reader may not see them, or they could not be read, which `admins_unanswered` says. */
		admins: v.nullable(v.array(v.string())),
		admins_unanswered: v.optional(v.boolean()),
		/** The catalog refuses to delete it. */
		protected: v.optional(v.boolean()),
		protected_by: v.optional(v.nullable(v.string())),
		/** The catalog refuses to delete or protect a project that is managed by `git`. */
		managed_by: v.optional(v.picklist(['git', 'self'])),
	}),
);

export const fetchProject = query(v.string(), async (project): Promise<ApiResult<ProjectSummary>> =>
	parsed(await catalogJSON(`/management/v1/projects/${enc(project)}`), ProjectSchema),
);

const VisibleProjectSchema = mirrors<Wire['ProjectResponse']>()(
	v.object({ project: v.string(), warehouses: v.array(v.object({ id: v.string() })) }),
);
export type VisibleProject = v.InferOutput<typeof VisibleProjectSchema>;
export const fetchVisibleProjects = query(async (): Promise<ApiResult<VisibleProject[]>> => {
	const result = parsed(
		await catalogListing('/management/v1/projects', 'projects'),
		mirrors<Wire['ProjectListing']>()(v.object({ projects: v.array(VisibleProjectSchema) })),
	);
	return result.ok ? { ok: true, data: result.data.projects } : result;
});

/** Creates a project, which must exist before a warehouse can be made in it. */
export const createProject = command(
	({ id }) => `Create project ${id}`,
	v.object({ id: v.string(), name: v.optional(v.nullable(v.string())) }),
	// `name` is not sent: the catalog keeps no project name and refuses an unknown field.
	async ({ id }): Promise<ApiResult<unknown>> => {
		const result = await catalogJSON('/management/v1/projects', {
			method: 'POST',
			body: JSON.stringify({ id }),
		});
		fetchVisibleProjects.refreshIfRead();
		return result;
	},
);

/** A protected project cannot be deleted until the protection is cleared. Needs `can_administer`, and answers 403 for a
 *  project that git declares. */
export const setProjectProtection = command(
	({ project, protect }) => `${protect ? 'Protect' : 'Clear the protection of'} project ${project}`,
	v.object({ project: v.string(), protect: v.boolean() }),
	async ({ project, protect }): Promise<ApiResult<Protection>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}/protection`, {
				method: 'POST',
				body: JSON.stringify({ protected: protect }),
			}),
			ProtectionSchema,
		);
		fetchProject.refreshIfRead(project);
		return result;
	},
);

/** Deletes an empty project; its warehouses must be deleted first. Needs `can_administer`.
 *
 *  A 409 means that it still holds warehouses, listed in the problem's `holds`, or that it is protected. A 404 also
 *  covers a project the reader may not delete. The caller must leave the project's page. */
export const deleteProject = command(
	(project) => `Delete project ${project}`,
	v.string(),
	async (project): Promise<ApiResult<{ project: string; tuples_revoked: number }>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}`, { method: 'DELETE' }),
			DeleteProjectSchema,
		);
		fetchVisibleProjects.refreshIfRead();
		return result;
	},
);

const NamespaceTablesSchema = mirrors<Wire['ListTablesResponse']>()(
	v.object({ tables: v.array(v.string()) }),
);
export const namespaceTables = query(
	v.string(),
	async (namespaceId): Promise<ApiResult<{ tables: string[] }>> =>
		parsed(
			await catalogListing(`/v1/namespace/${enc(namespaceId)}/table/list`, 'tables'),
			NamespaceTablesSchema,
		),
);
