import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import { ControlEventSchema, type ControlEvent } from '#lib/admin/control.ts';
import { warehouseOf } from '#lib/api/identifiers.ts';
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
		admins: v.array(v.string()),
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

/** `events` is named because `ControlEventSchema` checks itself against its model. */
const EventsPageSchema = mirrors<Wire['EventsResponse'], 'events'>()(
	v.object({ events: v.array(ControlEventSchema) }),
);

/** The 10 newest governance changes of a project, its roles, its labels, its warehouses and what lies in them. Only an
 *  estate admin may read them. */
export const projectEvents = query(
	v.object({ project: v.string(), warehouses: v.array(v.string()) }),
	async ({ project, warehouses }): Promise<ApiResult<ControlEvent[]>> => {
		// An event names a table, a namespace, a role or a label by its uuid. The first two carry the name they had, and the
		// others their project.
		const mine = ({ object_id, object_name, extra }: ControlEvent): boolean =>
			object_id === `project:${project}` ||
			extra.project === project ||
			warehouses.some((w) => object_id === `warehouse:${w}`) ||
			(typeof object_name === 'string' && warehouses.includes(warehouseOf(object_name)));
		const res = await catalogJSON('/management/v1/events?since=0');
		if (!res.ok) return res;
		const parsedPage = v.safeParse(EventsPageSchema, res.data);
		if (!parsedPage.success)
			return { ok: false, status: 502, detail: 'catalog contract drift: events page' };
		const events = parsedPage.output.events
			.filter(mine)
			.sort((a, b) => b.occurred_at.localeCompare(a.occurred_at))
			.slice(0, 10);
		return { ok: true, data: events };
	},
);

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

/** Deletes an empty project; its warehouses must be deleted first. Needs `can_administer`.
 *
 *  A 409 means that it still holds warehouses, listed in the problem's `holds`, or that it is protected. A 404 also
 *  covers a project the reader may not delete. The caller must leave the project's page. */
export const deleteProject = command(
	({ project, force }) => `${force ? 'Force-delete' : 'Delete'} project ${project}`,
	v.object({
		project: v.string(),
		/** Deletes the project even when it is protected; it still has to be empty. */
		force: v.optional(v.boolean()),
	}),
	async ({ project, force }): Promise<ApiResult<{ project: string; tuples_revoked: number }>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/projects/${enc(project)}${force ? '?force=true' : ''}`, {
				method: 'DELETE',
			}),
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
