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

/** The route of each page of a project's own. */
export const PROJECT_ROUTES = {
	overview: '/projects/[project]',
	warehouses: '/projects/[project]/(lists)/warehouses',
	namespaces: '/projects/[project]/(lists)/namespaces',
	tables: '/projects/[project]/(lists)/tables',
	members: '/projects/[project]/members',
	roles: '/projects/[project]/roles',
	access: '/projects/[project]/access',
	activity: '/projects/[project]/activity',
} as const;

export type ProjectPage = keyof typeof PROJECT_ROUTES;

/** The lists of what a project holds, under one tab strip. */
export const PROJECT_LISTS = [
	'warehouses',
	'namespaces',
	'tables',
] as const satisfies readonly ProjectPage[];

export function projectHref(project: string, page: ProjectPage = 'overview'): string {
	return resolve(PROJECT_ROUTES[page], { project: enc(project) });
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

/** The roles of a project, with one of them open. */
export const roleHref = (project: string, role: string): string =>
	`${projectHref(project, 'roles')}?role=${enc(role)}`;

/** A table's page; `query` is its query string, without the `?`. */
export function tableHref(scope: Scope, id: string, query = ''): string {
	const href =
		scope === null
			? resolve('/estate/tables/[table]', { table: enc(id) })
			: resolve('/projects/[project]/tables/[table]', { project: enc(scope), table: enc(id) });
	return query ? `${href}?${query}` : href;
}

/** The workbench with a table on it, at the version that `query` names, if any; `query` as {@link tableHref} takes it. */
export function workbenchHref(table: string, query = ''): string {
	const params = new URLSearchParams(query);
	// The workbench shows every side at once.
	params.delete('tab');
	return `${resolve('/workbench')}?${new URLSearchParams([['table', table], ...params])}`;
}

export function objectHref(scope: Scope, kind: ObjectKind, id: string): string {
	if (kind === 'warehouse') return warehouseHref(scope, id);
	if (kind === 'namespace') return namespaceHref(scope, id);
	return tableHref(scope, id);
}

/** Where an object's Access is, or `null` for a kind that has no page. */
export function accessHref(scope: Scope, kind: string, id: string): string | null {
	switch (kind) {
		case 'project':
			return projectHref(id, 'access');
		case 'warehouse':
			return `${warehouseHref(scope, id)}?tab=access`;
		case 'namespace':
			return `${namespaceHref(scope, id)}?tab=access`;
		case 'table':
			return tableHref(scope, id, 'tab=access');
		default:
			return null;
	}
}
