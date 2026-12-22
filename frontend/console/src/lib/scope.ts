/**
 * Where a catalog object's page is: under the project that holds it, or under `/estate/…` when it lies in a
 * warehouse no project owns.
 *
 * A link that names the wrong project (a lineage edge into another project's table) still lands right:
 * `#lib/pages/ScopeCheck.svelte` moves the page under the project its warehouse belongs to.
 */
import { resolve } from '$app/paths';

/** The project a page is in, or `null` when no project owns the warehouse. */
export type Scope = string | null;

export type ObjectKind = 'warehouse' | 'namespace' | 'table';

const enc = encodeURIComponent;

/** The scope of the page whose route parameters are `params`. */
export function scopeOf(params: Partial<Record<string, string>>): Scope {
	return params['project'] ?? null;
}

/** A project's page; its Overview when `page` is empty. */
export function projectHref(
	project: string,
	page: '' | 'members' | 'roles' | 'access' | 'activity' = '',
): string {
	const p = { project: enc(project) };
	if (page === 'members') return resolve('/projects/[project]/members', p);
	if (page === 'roles') return resolve('/projects/[project]/roles', p);
	if (page === 'access') return resolve('/projects/[project]/access', p);
	if (page === 'activity') return resolve('/projects/[project]/activity', p);
	return resolve('/projects/[project]', p);
}

export function warehouseHref(scope: Scope, id: string): string {
	return scope === null
		? resolve('/estate/warehouses/[warehouse]', { warehouse: enc(id) })
		: resolve('/projects/[project]/warehouses/[warehouse]', {
				project: enc(scope),
				warehouse: enc(id),
			});
}

export function namespaceHref(scope: Scope, id: string): string {
	return scope === null
		? resolve('/estate/namespaces/[namespace]', { namespace: enc(id) })
		: resolve('/projects/[project]/namespaces/[namespace]', {
				project: enc(scope),
				namespace: enc(id),
			});
}

/** A table's page; `query` is its query string, without the `?`. */
export function tableHref(scope: Scope, id: string, query = ''): string {
	const href =
		scope === null
			? resolve('/estate/tables/[table]', { table: enc(id) })
			: resolve('/projects/[project]/tables/[table]', { project: enc(scope), table: enc(id) });
	return query ? `${href}?${query}` : href;
}

export function objectHref(scope: Scope, kind: ObjectKind, id: string): string {
	if (kind === 'warehouse') return warehouseHref(scope, id);
	if (kind === 'namespace') return namespaceHref(scope, id);
	return tableHref(scope, id);
}
