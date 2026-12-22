/**
 * What a project's lists read of its warehouses, one request for each, so that a write's refresh of one warehouse
 * reaches every list that shows it.
 */
import type { ApiResult } from '#lib/api/client.ts';
import { readFailure } from './project-of.ts';
import type { FoundTables } from './remote/catalog.api.ts';
import { fetchWarehouseNamespaces } from './remote/warehouses.api.ts';

export type UnreadWarehouse = { warehouse: string; reason: string };

export type WarehouseNamespaces = {
	/** Ids, `<warehouse>$<name>`. */
	namespaces: string[];
	/** The warehouses whose listing failed; a deactivated one answers 403. A page must name them, because their
	 *  namespaces are missing from the answer. */
	unread: UnreadWarehouse[];
};

/** The namespaces directly under each warehouse. */
export async function listNamespaces(warehouses: readonly string[]): Promise<WarehouseNamespaces> {
	const listings = await Promise.all(
		warehouses.map(async (warehouse) => ({
			warehouse,
			listing: await fetchWarehouseNamespaces(warehouse),
		})),
	);
	const namespaces: string[] = [];
	const unread: UnreadWarehouse[] = [];
	for (const { warehouse, listing } of listings) {
		if (listing.ok) namespaces.push(...listing.data.namespaces);
		else
			unread.push({ warehouse, reason: readFailure(`warehouse ${warehouse} namespaces`, listing) });
	}
	return { namespaces, unread };
}

/** Several reads of tables as one: undefined while one is still out, and the first failure when one failed, since a
 *  list without that warehouse's tables would read as their absence. */
export function joinTables(
	answers: readonly (ApiResult<FoundTables> | undefined)[],
): ApiResult<FoundTables> | undefined {
	const joined: FoundTables = { tables: [], more: false };
	for (const answer of answers) {
		if (answer === undefined) return undefined;
		if (!answer.ok) return answer;
		joined.tables.push(...answer.data.tables);
		joined.more ||= answer.data.more;
	}
	return { ok: true, data: joined };
}
