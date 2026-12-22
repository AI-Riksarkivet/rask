import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { DropNamespaceResponseSchema, type DropNamespace } from '../catalog';
import { tableListsChanged, TrashEntrySchema, type TrashEntry } from './catalog.api';
import { fetchWarehouseNamespaces } from './warehouses.api';
import { parentNamespaceOrNull, warehouseOf } from '#lib/api/identifiers.ts';
import {
	PolicyDeleteSchema,
	PolicyDescribeSchema,
	PolicyResponseSchema,
	PolicySetSchema,
	type Policy,
	type PolicyDelete,
} from '#lib/policies.ts';

import { catalogJSON, parsed } from '#lib/doors.ts';
import { namespaceTables } from '#lib/remote/warehouses.api.ts';

// A namespace's drop, trash and maintenance policy. The writes need `can_delete` on the namespace.

const enc = encodeURIComponent;

/** The namespace's maintenance policy; null when none is set, and the estate's defaults apply. */
export const fetchNamespacePolicy = query(
	v.object({ namespace: v.string() }),
	async ({ namespace }): Promise<ApiResult<Policy | null>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/policy/describe`, {
				method: 'POST',
			}),
			PolicyDescribeSchema,
		);
		return result.ok ? { ok: true, data: result.data.set ? result.data : null } : result;
	},
);

/** Sets the policy of every table under the namespace that has none of its own. */
export const setNamespacePolicy = command(
	({ namespace }) => `Set the maintenance policy of namespace ${namespace}`,
	v.object({ namespace: v.string(), policy: PolicySetSchema }),
	async ({ namespace, policy }): Promise<ApiResult<Policy>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/policy/set`, {
				method: 'POST',
				body: JSON.stringify(policy),
			}),
			PolicyResponseSchema,
		);
		if (result.ok) void fetchNamespacePolicy({ namespace }).refresh();
		return result;
	},
);

/** Succeeds where no policy is set too. */
export const deleteNamespacePolicy = command(
	({ namespace }) => `Remove the maintenance policy of namespace ${namespace}`,
	v.object({ namespace: v.string() }),
	async ({ namespace }): Promise<ApiResult<PolicyDelete>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/policy/delete`, {
				method: 'POST',
			}),
			PolicyDeleteSchema,
		);
		if (result.ok) void fetchNamespacePolicy({ namespace }).refresh();
		return result;
	},
);

/** Reads again every listing that names the namespace or its tables. */
function namespacesChanged(namespace: string): void {
	tableListsChanged(namespace);
	void fetchWarehouseNamespaces(warehouseOf(namespace)).refresh();
	const parent = parentNamespaceOrNull(namespace);
	if (parent !== null && parent !== warehouseOf(namespace))
		fetchWarehouseNamespaces.refreshIfRead(parent);
	namespaceTables.refreshIfRead(namespace);
}

/** Drops a namespace; `cascade` also drops the tables inside, and without it the catalog refuses one that is not
 *  empty. */
export const dropNamespace = command(
	({ namespace, cascade }) =>
		cascade ? `Drop namespace ${namespace} and its tables` : `Drop namespace ${namespace}`,
	v.object({ namespace: v.string(), cascade: v.boolean() }),
	async ({ namespace, cascade }): Promise<ApiResult<DropNamespace>> => {
		const result = parsed(
			await catalogJSON(`/v1/namespace/${enc(namespace)}/drop`, {
				method: 'POST',
				body: JSON.stringify({ behavior: cascade ? 'Cascade' : 'Restrict' }),
			}),
			DropNamespaceResponseSchema,
		);
		if (result.ok) namespacesChanged(namespace);
		return result;
	},
);

/** Tells whether the namespace exists for this caller. */
export const describeNamespace = query(v.string(), async (namespace): Promise<ApiResult<unknown>> =>
	catalogJSON(`/v1/namespace/${enc(namespace)}/describe`, { method: 'POST', body: '{}' }),
);

/** The dropped namespaces that held this name and are still in the trash. With none, the answer is an empty list where
 * a namespace has the name now, and a 404 where none has. */
export const fetchNamespaceTasks = query(
	v.string(),
	async (namespace): Promise<ApiResult<TrashEntry[]>> =>
		parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/tasks`),
			v.array(TrashEntrySchema),
		),
);

/** Recovers a dropped namespace and what was dropped with it. Give the `uuid` where several dropped namespaces
 *  held the name: without it the catalog answers 409. */
export const undropNamespace = command(
	({ namespace }) => `Undrop namespace ${namespace}`,
	v.object({ namespace: v.string(), uuid: v.optional(v.string()) }),
	async ({ namespace, uuid }): Promise<ApiResult<unknown>> => {
		const query = uuid === undefined ? '' : `?uuid=${enc(uuid)}`;
		const result = await catalogJSON(`/management/v1/namespace/${enc(namespace)}/undrop${query}`, {
			method: 'POST',
		});
		if (result.ok) namespacesChanged(namespace);
		return result;
	},
);
