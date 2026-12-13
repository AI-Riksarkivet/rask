/**
 * How a person reads a catalog object: by its path, warehouse first, then each namespace, then the
 * table, and never by the flat `$` identifier the doors take (that one is for copying, beside the name).
 *
 * The breadcrumb of every page inside a project starts at the project (ADR 0236): project › warehouse ›
 * namespace(s) › table, each a link to its own page, or project › Members (Roles, Access, Activity). What lies in the estate's own
 * warehouse starts at the Estate group instead. Every id names its whole path, so the trail is read off
 * the route alone, with no request.
 */
import type { ShellCrumb } from '#lib/shell/index.ts';
import { DELIMITER, childId } from '#lib/api/identifiers.ts';
import { namespaceHref, projectHref, tableHref, warehouseHref, type Scope } from '#lib/scope.ts';

/** The names of a project's own pages, one per page across the sidebar, the crumb, the h1 and the title. */
export const PROJECT_PAGE_NAMES = {
	overview: 'Overview',
	warehouses: 'Warehouses',
	members: 'Members',
	roles: 'Roles',
	access: 'Access',
	activity: 'Activity',
} as const;

/** The separator a person reads between the levels of a path. */
const PATH_SEPARATOR = ' › ';

/** The object's path for a person: `acme$bronze$orders` reads `acme › bronze › orders`. */
export function catalogPath(id: string): string {
	return id.split(DELIMITER).join(PATH_SEPARATOR);
}

/** A namespace's path inside its warehouse, for a list that prints the warehouse in a column of its
 *  own: `acme$workbench_demo$corpus` reads `workbench_demo › corpus`. */
export function pathInWarehouse(id: string): string {
	return catalogPath(id.split(DELIMITER).slice(1).join(DELIMITER));
}

/** The route parameter that names the object on each catalog object page, and whether it is a table. */
const OBJECT_PAGES: Readonly<Record<string, { param: string; table: boolean }>> = {
	'/projects/[project]/warehouses/[warehouse]': { param: 'warehouse', table: false },
	'/projects/[project]/namespaces/[namespace]': { param: 'namespace', table: false },
	'/projects/[project]/tables/[table]': { param: 'table', table: true },
	'/estate/warehouses/[warehouse]': { param: 'warehouse', table: false },
	'/estate/namespaces/[namespace]': { param: 'namespace', table: false },
	'/estate/tables/[table]': { param: 'table', table: true },
};

/** A project's own pages below its Overview, by the name the sidebar gives them. */
const PROJECT_PAGES: Readonly<Record<string, string>> = {
	'/projects/[project]/members': PROJECT_PAGE_NAMES.members,
	'/projects/[project]/roles': PROJECT_PAGE_NAMES.roles,
	'/projects/[project]/access': PROJECT_PAGE_NAMES.access,
	'/projects/[project]/activity': PROJECT_PAGE_NAMES.activity,
};

/** The crumb of each level of the object `id`, the last the object itself. */
function levels(scope: Scope, id: string, isTable: boolean): ShellCrumb[] {
	const segments = id.split(DELIMITER);
	return segments.map((label, i): ShellCrumb => {
		const prefix = segments.slice(1, i + 1).reduce(childId, segments[0] ?? '');
		const href =
			i === 0
				? warehouseHref(scope, prefix)
				: isTable && i === segments.length - 1
					? tableHref(scope, prefix)
					: namespaceHref(scope, prefix);
		return { id: href, label, href, page: true };
	});
}

/**
 * The breadcrumb for the route `routeId` with `params`: on a project's pages the project, then its page
 * or one crumb per level of the object's path; on the estate's own warehouse's pages Estate, then the
 * levels. `null` for any other route, whose breadcrumb is its own path.
 */
export function catalogTrail(
	routeId: string | null,
	params: Partial<Record<string, string>>,
): ShellCrumb[] | null {
	if (routeId === null) return null;
	const project = params['project'];
	const object = OBJECT_PAGES[routeId];
	const id = object === undefined ? undefined : params[object.param];
	if (project === undefined) {
		if (object === undefined || !id) return null;
		const estate: ShellCrumb = { id: '/estate', label: 'Estate', href: '/estate', page: false };
		return [estate, ...levels(null, id, object.table)];
	}
	const home = projectHref(project);
	const root: ShellCrumb = { id: home, label: project, href: home, page: true };
	if (routeId === '/projects/[project]') return [root];
	const own = PROJECT_PAGES[routeId];
	if (own !== undefined) {
		const href = `${home}/${routeId.split('/').at(-1) ?? ''}`;
		return [root, { id: href, label: own, href, page: true }];
	}
	if (object === undefined || !id) return [root];
	return [root, ...levels(project, id, object.table)];
}
