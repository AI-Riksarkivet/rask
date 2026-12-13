/**
 * Where a catalog object's page is (ADR 0236): every warehouse, namespace and table is reached under the
 * project that holds it, `/projects/<project>/{warehouses,namespaces,tables}/<id>`, and what lies in the
 * estate's own warehouse, which no project owns, under `/estate/…`. The project in the URL is a view, not a
 * boundary: every read is still the catalog's answer within the reader's grants.
 *
 * A link names the project the page it sits on is in, or the project its caller knows the object to be in.
 * A link that names the wrong project (a lineage edge into another project's table) still lands right:
 * the object's page reads the project of its warehouse and goes to the page under that one
 * (`#lib/pages/ScopeCheck.svelte`).
 */
import { resolve } from '$app/paths';

/** The project a page is in, or `null` for the estate's own warehouse and what lies in it. */
export type Scope = string | null;

/** The three kinds of catalog object with a page of their own. */
export type ObjectKind = 'warehouse' | 'namespace' | 'table';

const enc = encodeURIComponent;

/** The scope of the page whose route parameters are `params`: its project, or `null` off any project. */
export function scopeOf(params: Partial<Record<string, string>>): Scope {
	return params['project'] ?? null;
}

/** The project's own pages: its Overview, its Members, its Roles, its Access and its Activity. */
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

/** A warehouse's page under `scope`. */
export function warehouseHref(scope: Scope, id: string): string {
	return scope === null
		? resolve('/estate/warehouses/[warehouse]', { warehouse: enc(id) })
		: resolve('/projects/[project]/warehouses/[warehouse]', {
				project: enc(scope),
				warehouse: enc(id),
			});
}

/** A namespace's page under `scope`. */
export function namespaceHref(scope: Scope, id: string): string {
	return scope === null
		? resolve('/estate/namespaces/[namespace]', { namespace: enc(id) })
		: resolve('/projects/[project]/namespaces/[namespace]', {
				project: enc(scope),
				namespace: enc(id),
			});
}

/** A table's page under `scope`, with `query` (no leading `?`) as its query string: a tab, a version. */
export function tableHref(scope: Scope, id: string, query = ''): string {
	const href =
		scope === null
			? resolve('/estate/tables/[table]', { table: enc(id) })
			: resolve('/projects/[project]/tables/[table]', { project: enc(scope), table: enc(id) });
	return query ? `${href}?${query}` : href;
}

/** The page of an object of `kind`. */
export function objectHref(scope: Scope, kind: ObjectKind, id: string): string {
	if (kind === 'warehouse') return warehouseHref(scope, id);
	if (kind === 'namespace') return namespaceHref(scope, id);
	return tableHref(scope, id);
}
