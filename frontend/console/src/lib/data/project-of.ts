/**
 * The project a catalog object belongs to, read from data the lists already hold: a warehouse names its
 * project, and every namespace and table id begins with its warehouse (ADR 0206), so a namespace and a
 * table belong to the project of the warehouse their id opens with. The estate's own warehouse
 * (`lance_catalog`, on the catalog's own root) has no registry record and belongs to no project.
 */
import type { ApiResult } from '#lib/api/client.ts';
import { warehouseOf } from '#lib/api/identifiers.ts';

/** Where the projects the caller can see stand. */
export type VisibleProjectsState =
	| { kind: 'loading' }
	| { kind: 'ready'; ids: ReadonlySet<string> }
	| { kind: 'failed'; reason: string };

/** What a list needs to tell a row's project: each registered warehouse's project. */
export type ProjectIndex = { warehouses: ReadonlyMap<string, string> };

export function projectIndex(warehouses: readonly { id: string; project: string }[]): ProjectIndex {
	return { warehouses: new Map(warehouses.map((w) => [w.id, w.project])) };
}

/**
 * The project a catalog object belongs to — a warehouse, a namespace, a table or a hold's table: that
 * of the warehouse its id opens with, or null for a warehouse with no registry record (the estate's own)
 * or one the caller cannot see.
 */
export function projectOf(index: ProjectIndex, id: string): string | null {
	return index.warehouses.get(warehouseOf(id)) ?? null;
}

/**
 * Where a list's project index stands. A project's list shows rows only once it is `ready`: while it
 * is `loading` the list shows its loading state, and when it `failed` the list says why, rather than
 * showing every row as though each were the project's, or none as though the project had none.
 */
export type ProjectIndexState =
	| { kind: 'loading' }
	| { kind: 'ready'; index: ProjectIndex }
	| { kind: 'failed'; reason: string };

/** Why a read the index needs failed, in words a reader can act on. */
export function readFailure(read: string, failure: { status: number; detail: string }): string {
	if (failure.status === 0) return `the ${read} read could not reach the catalog`;
	const detail = failure.detail ? `: ${failure.detail}` : '';
	return `the ${read} read answered HTTP ${failure.status}${detail}`;
}

/**
 * The warehouses no project owns (the estate's own, `lance_catalog` by default): those the root
 * listing (`GET /v1/namespace/$/list`) answers and the registry (`GET /management/v1/warehouses`) holds
 * no record of. No door names the estate's warehouse outright, and both listings are judged on the same
 * relation, so the difference is it, and only for a reader who may see it. Null until both answered.
 */
export function estateWarehouseIds(
	served: ApiResult<{ namespaces: readonly string[] }> | undefined,
	registered: ApiResult<readonly { id: string }[]> | undefined,
): string[] | null {
	if (!served?.ok || !registered?.ok) return null;
	const known = new Set(registered.data.map((w) => w.id));
	return served.data.namespaces.filter((id) => !known.has(id));
}
