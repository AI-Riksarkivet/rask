import { command, query } from '#lib/reads.svelte.ts';
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { DropNamespaceResponseSchema, type DropNamespace } from '../catalog';
import { ProtectionSchema, type Protection } from '../protection.svelte.ts';
import { tableListsChanged, trashChanged, TrashEntrySchema, type TrashEntry } from './catalog.api';
import { fetchLabelledObjects } from './labels.api.ts';
import { fetchWarehouseNamespaces } from './warehouses.api';
import { catalogPath } from '#lib/catalog-trail.ts';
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
	({ namespace }) => `Set the maintenance policy of namespace ${catalogPath(namespace)}`,
	v.object({ namespace: v.string(), policy: PolicySetSchema }),
	async ({ namespace, policy }): Promise<ApiResult<Policy>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/policy/set`, {
				method: 'POST',
				body: JSON.stringify(policy),
			}),
			PolicyResponseSchema,
		);
		fetchNamespacePolicy.refreshIfRead({ namespace });
		return result;
	},
);

/** Succeeds where no policy is set too. */
export const deleteNamespacePolicy = command(
	({ namespace }) => `Remove the maintenance policy of namespace ${catalogPath(namespace)}`,
	v.object({ namespace: v.string() }),
	async ({ namespace }): Promise<ApiResult<PolicyDelete>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/policy/delete`, {
				method: 'POST',
			}),
			PolicyDeleteSchema,
		);
		fetchNamespacePolicy.refreshIfRead({ namespace });
		return result;
	},
);

export const fetchNamespaceProtection = query(
	v.string(),
	async (namespace): Promise<ApiResult<Protection>> =>
		parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/protection`),
			ProtectionSchema,
		),
);

/** A protected namespace, and one that holds it, cannot be dropped until the protection is cleared. */
export const setNamespaceProtection = command(
	({ namespace, protect }) =>
		`${protect ? 'Protect' : 'Clear the protection of'} namespace ${catalogPath(namespace)}`,
	v.object({ namespace: v.string(), protect: v.boolean() }),
	async ({ namespace, protect }): Promise<ApiResult<Protection>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/namespace/${enc(namespace)}/protection`, {
				method: 'POST',
				body: JSON.stringify({ protected: protect }),
			}),
			ProtectionSchema,
		);
		fetchNamespaceProtection.refreshIfRead(namespace);
		return result;
	},
);

/** Reads again every listing that names the namespace or its tables, the trash included. */
function namespacesChanged(namespace: string): void {
	trashChanged(namespace);
	tableListsChanged(namespace);
	fetchLabelledObjects.refreshEveryRead();
	fetchWarehouseNamespaces.refreshIfRead(warehouseOf(namespace));
	const parent = parentNamespaceOrNull(namespace);
	if (parent !== null && parent !== warehouseOf(namespace))
		fetchWarehouseNamespaces.refreshIfRead(parent);
	namespaceTables.refreshIfRead(namespace);
}

/** Drops a namespace with everything in it. */
export const dropNamespace = command(
	({ namespace }) => `Drop namespace ${catalogPath(namespace)}`,
	v.object({ namespace: v.string() }),
	async ({ namespace }): Promise<ApiResult<DropNamespace>> => {
		const result = parsed(
			await catalogJSON(`/v1/namespace/${enc(namespace)}/drop`, {
				method: 'POST',
				body: JSON.stringify({ behavior: 'Cascade' }),
			}),
			DropNamespaceResponseSchema,
		);
		namespacesChanged(namespace);
		return result;
	},
);

/** The property that holds a namespace's uuid. */
const UUID = 'rask.uuid';

/** Tells whether the namespace exists for this caller, and which one has the name now. */
export const describeNamespace = query(
	v.string(),
	async (namespace): Promise<ApiResult<{ uuid: string | null }>> => {
		const result = parsed(
			await catalogJSON(`/v1/namespace/${enc(namespace)}/describe`, { method: 'POST', body: '{}' }),
			mirrors<components['schemas']['DescribeNamespaceResponse']>()(
				v.object({ properties: v.optional(v.nullable(v.record(v.string(), v.string()))) }),
			),
		);
		return result.ok
			? { ok: true, data: { uuid: result.data.properties?.[UUID] ?? null } }
			: result;
	},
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

/** Restores a dropped namespace and what was dropped with it. `uuid`, because several dropped ones may have had the name. */
export const undropNamespace = command(
	({ namespace }) => `Restore namespace ${catalogPath(namespace)}`,
	v.object({ namespace: v.string(), uuid: v.string() }),
	async ({ namespace, uuid }): Promise<ApiResult<unknown>> => {
		const result = await catalogJSON(
			`/management/v1/namespace/${enc(namespace)}/undrop?uuid=${enc(uuid)}`,
			{ method: 'POST' },
		);
		namespacesChanged(namespace);
		// The page that offers the restore holds this namespace's 404 in the cache.
		describeNamespace.refreshIfRead(namespace);
		return result;
	},
);
