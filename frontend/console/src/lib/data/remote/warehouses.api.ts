import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import type { ApiResult } from '#lib/api/client.ts';
import type { CreateWarehouse, Warehouse } from '../catalog';

import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import { childId, DELIMITER, warehouseOf } from '#lib/api/identifiers.ts';

import { fetchProject, fetchVisibleProjects, namespaceTables } from '#lib/remote/warehouses.api.ts';

type Wire = components['schemas'];

const enc = encodeURIComponent;

const DeleteProfileSchema = v.object({
	mode: v.picklist(['hard', 'soft', 'estate']),
	grace_days: v.optional(v.nullable(v.number())),
});

const WarehouseSchema = mirrors<Wire['WarehouseResponse']>()(
	v.object({
		id: v.string(),
		project: v.string(),
		bucket: v.string(),
		root_uri: v.string(),
		created_at: v.string(),
		status: v.picklist(['active', 'deactivated']),
		/** `"git"` for a warehouse git declares: the catalog refuses to deactivate or delete it. */
		managed_by: v.optional(v.picklist(['git', 'self'])),
		/** Its own; absent where the estate's default applies. */
		delete_profile: v.optional(v.nullable(DeleteProfileSchema)),
		/** What a drop in it does now. */
		effective_delete_profile: DeleteProfileSchema,
	}),
);

/** What the delete did, which may be less than was asked. `bucket` is named when it was kept too; `bucket_purged`
 *  says whether its bytes are gone, and `bucket_missing` that the bucket no longer existed, whatever was asked. */
const DeleteWarehouseSchema = mirrors<Wire['DeleteWarehouseResponse']>()(
	v.object({
		id: v.string(),
		bucket: v.string(),
		namespaces_dropped: v.array(v.string()),
		tables_removed: v.array(v.string()),
		tuples_revoked: v.number(),
		bucket_missing: v.boolean(),
		bucket_purged: v.boolean(),
		objects_purged: v.number(),
	}),
);
export type DeletedWarehouse = v.InferOutput<typeof DeleteWarehouseSchema>;

/** Every registered warehouse the caller may see. */
export const fetchWarehouses = query(async (): Promise<ApiResult<Warehouse[]>> => {
	const result = parsed(
		await catalogListing('/management/v1/warehouses', 'warehouses'),
		mirrors<Wire['WarehouseListing']>()(v.object({ warehouses: v.array(WarehouseSchema) })),
	);
	return result.ok ? { ok: true, data: result.data.warehouses } : result;
});

/** One warehouse's record. The estate's own warehouse has none and answers 404. */
export const fetchWarehouse = query(v.string(), async (id): Promise<ApiResult<Warehouse>> =>
	parsed(await catalogJSON(`/management/v1/warehouses/${enc(id)}`), WarehouseSchema),
);

/** How many tables and namespaces lie in a warehouse, or beneath one of its namespaces. Those the reader may not see
 *  count too. */
export const fetchWarehouseCounts = query(
	v.object({ warehouse: v.string(), namespace: v.optional(v.string()) }),
	async ({ warehouse, namespace }): Promise<ApiResult<{ tables: number; namespaces: number }>> =>
		parsed(
			await catalogJSON(
				`/management/v1/warehouses/${enc(warehouse)}/statistics${namespace === undefined ? '' : `?namespace=${enc(namespace)}`}`,
			),
			mirrors<Wire['WarehouseStatistics']>()(
				v.object({ tables: v.number(), namespaces: v.number() }),
			),
		),
);

/** The names of an id's children; `childId` makes the ids. */
const ChildNamesSchema = mirrors<Wire['ListNamespacesResponse']>()(
	v.object({ namespaces: v.array(v.string()) }),
);

/** Every warehouse the caller may see, the estate's own included, which `fetchWarehouses` leaves out. */
export const fetchServedWarehouses = query(async (): Promise<ApiResult<{ namespaces: string[] }>> =>
	parsed(
		// The root's id is the bare delimiter.
		await catalogListing(`/v1/namespace/${enc(DELIMITER)}/list`, 'namespaces'),
		ChildNamesSchema,
	),
);

/** The ids of the namespaces directly under a warehouse or a namespace, those the caller may see. */
export const fetchWarehouseNamespaces = query(
	v.string(),
	async (id): Promise<ApiResult<{ namespaces: string[] }>> => {
		const result = parsed(
			await catalogListing(`/v1/namespace/${enc(id)}/list`, 'namespaces'),
			ChildNamesSchema,
		);
		return result.ok
			? { ok: true, data: { namespaces: result.data.namespaces.map((name) => childId(id, name)) } }
			: result;
	},
);

/** Reads the warehouses again, the projects, each listed with its own, and the record of `project`; `null` reads every
 *  project's record.
 *  The estate's own warehouses are those of `fetchServedWarehouses` that `fetchWarehouses` leaves out, so the two are
 *  read together, or a deleted one would pass for the estate's. */
function warehousesChanged(project: string | null): void {
	fetchWarehouses.refreshIfRead();
	fetchServedWarehouses.refreshIfRead();
	fetchVisibleProjects.refreshIfRead();
	if (project === null) fetchProject.refreshEveryRead();
	else fetchProject.refreshIfRead(project);
}

/** Creates a warehouse in `project`, which must exist. Needs `can_create_warehouse`. */
export const createWarehouse = command(
	({ id, project }) => `Create warehouse ${id} in project ${project}`,
	v.object({
		id: v.string(),
		project: v.string(),
		bucket: v.optional(v.nullable(v.string())),
		// The generated body type requires it; no form asks for it.
		protected: v.optional(v.boolean(), false),
	}),
	async (body: CreateWarehouse): Promise<ApiResult<Warehouse>> => {
		const result = parsed(
			await catalogJSON('/management/v1/warehouses', {
				method: 'POST',
				body: JSON.stringify(body),
			}),
			WarehouseSchema,
		);
		warehousesChanged(body.project);
		return result;
	},
);

export const setWarehouseActive = command(
	({ id, active }) => `${active ? 'Activate' : 'Deactivate'} warehouse ${id}`,
	v.object({ id: v.string(), active: v.boolean() }),
	async ({ id, active }): Promise<ApiResult<Warehouse>> => {
		const result = parsed(
			await catalogJSON(
				`/management/v1/warehouses/${enc(id)}/${active ? 'activate' : 'deactivate'}`,
				{
					method: 'POST',
				},
			),
			WarehouseSchema,
		);
		warehousesChanged(result.ok ? result.data.project : null);
		return result;
	},
);

/** Deletes a warehouse. Needs `can_administer` on its project.
 *
 *  - `cascade` also drops its namespaces with everything in them. Without it a warehouse that holds namespaces is
 *    refused with 409, and `holds` lists them.
 *  - `purgeBucket` also deletes the bucket's data, which cannot be undone.
 *  - `force` overrides deletion protection, also that of what the cascade drops. It gives no permission.
 *
 *  A 404 can also mean that the caller does not administer the project. */
export const deleteWarehouse = command(
	({ id, cascade, purgeBucket, force }) =>
		`${force ? 'Force-delete' : 'Delete'} warehouse ${id}${cascade ? ' with its namespaces' : ''}${purgeBucket ? ', purging its bucket' : ''}`,
	v.object({
		id: v.string(),
		cascade: v.optional(v.boolean()),
		purgeBucket: v.optional(v.boolean()),
		force: v.optional(v.boolean()),
	}),
	async ({
		id,
		cascade,
		purgeBucket,
		force,
	}): Promise<ApiResult<v.InferOutput<typeof DeleteWarehouseSchema>>> => {
		const q = new URLSearchParams();
		if (cascade) q.set('cascade', 'true');
		if (purgeBucket) q.set('purge_bucket', 'true');
		if (force) q.set('force', 'true');
		const qs = q.toString();
		const result = parsed(
			await catalogJSON(`/management/v1/warehouses/${enc(id)}${qs ? `?${qs}` : ''}`, {
				method: 'DELETE',
			}),
			DeleteWarehouseSchema,
		);
		warehousesChanged(null);
		// One that failed half way has dropped a part of what was in it.
		if (!result.ok) {
			fetchWarehouseNamespaces.refreshEveryRead((above) => warehouseOf(above) === id);
			namespaceTables.refreshEveryRead((namespace) => warehouseOf(namespace) === id);
		}
		return result;
	},
);

/** Creates a namespace directly under a warehouse; a name that is taken answers 409. Needs
 *  `can_create_namespace` on the warehouse. */
export const createWarehouseNamespace = command(
	({ warehouse, name }) => `Create namespace ${name} in warehouse ${warehouse}`,
	v.object({ warehouse: v.string(), name: v.string() }),
	async ({ warehouse, name }): Promise<ApiResult<unknown>> => {
		const result = await catalogJSON(`/v1/namespace/${enc(childId(warehouse, name))}/create`, {
			method: 'POST',
			body: JSON.stringify({ mode: 'Create' }),
		});
		fetchWarehouseNamespaces.refreshIfRead(warehouse);
		return result;
	},
);
