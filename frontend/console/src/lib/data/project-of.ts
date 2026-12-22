/**
 * The project a catalog object belongs to: every id begins with its warehouse, and a warehouse's record names
 * its project. The estate's own warehouse has no record and belongs to no project.
 */
import type { ApiResult } from '#lib/api/client.ts';
import { warehouseOf } from '#lib/api/identifiers.ts';

export type VisibleProjectsState =
	| { kind: 'loading' }
	| { kind: 'ready'; ids: ReadonlySet<string> }
	| { kind: 'failed'; reason: string };

/** Each registered warehouse's project, by warehouse id. */
export type ProjectIndex = { warehouses: ReadonlyMap<string, string> };

export function projectIndex(warehouses: readonly { id: string; project: string }[]): ProjectIndex {
	return { warehouses: new Map(warehouses.map((w) => [w.id, w.project])) };
}

/** The project of any warehouse, namespace or table id; null for the estate's own warehouse and for one the
 *  caller cannot see. */
export function projectOf(index: ProjectIndex, id: string): string | null {
	return index.warehouses.get(warehouseOf(id)) ?? null;
}

/** A project's list may show rows only when this is `ready`: before that nobody knows which rows are its own. */
export type ProjectIndexState =
	| { kind: 'loading' }
	| { kind: 'ready'; index: ProjectIndex }
	| { kind: 'failed'; reason: string };

export function readFailure(read: string, failure: { status: number; detail: string }): string {
	if (failure.status === 0) return `the ${read} read could not reach the catalog`;
	const detail = failure.detail ? `: ${failure.detail}` : '';
	return `the ${read} read answered HTTP ${failure.status}${detail}`;
}

/**
 * The warehouses no project owns: those the root listing (`served`) names and the registry holds no record of.
 * No door names the estate's own warehouse. Null until both reads answered.
 */
export function estateWarehouseIds(
	served: ApiResult<{ namespaces: readonly string[] }> | undefined,
	registered: ApiResult<readonly { id: string }[]> | undefined,
): string[] | null {
	if (!served?.ok || !registered?.ok) return null;
	const known = new Set(registered.data.map((w) => w.id));
	return served.data.namespaces.filter((id) => !known.has(id));
}
