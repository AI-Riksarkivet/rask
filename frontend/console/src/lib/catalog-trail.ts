/**
 * How a person reads a catalog object: by its path, never by the `$` identifier the doors take. Every id
 * names its whole path, so a page's breadcrumb is read off its route, with no request.
 */
import type { ShellCrumb } from '#lib/shell/index.ts';
import { DELIMITER, childId, leafSegment } from '#lib/api/identifiers.ts';
import {
	namespaceHref,
	PROJECT_LISTS,
	PROJECT_ROUTES,
	projectHref,
	tableHref,
	warehouseHref,
	type ProjectPage,
	type Scope,
} from '#lib/scope.ts';

/** The names of a project's own pages, for the sidebar, the crumb, the h1 and the title. */
export const PROJECT_PAGE_NAMES = {
	overview: 'Overview',
	warehouses: 'Warehouses',
	namespaces: 'Namespaces',
	tables: 'Tables',
	members: 'Members',
	roles: 'Roles',
	access: 'Access',
	activity: 'Activity',
} as const satisfies Record<ProjectPage, string>;

const PATH_SEPARATOR = ' › ';

/** `acme$bronze$orders` reads `acme › bronze › orders`. */
export function catalogPath(id: string): string {
	return id.split(DELIMITER).join(PATH_SEPARATOR);
}

/** The path below the warehouse: `acme$bronze$corpus` reads `bronze › corpus`. */
export function pathInWarehouse(id: string): string {
	return catalogPath(id.split(DELIMITER).slice(1).join(DELIMITER));
}

/** A short name for each of some tables: its own name, or its path below the warehouse where another of them has that name. */
export function shortNames(ids: readonly string[]): Map<string, string> {
	const each = [...new Set(ids)];
	const leaves = each.map(leafSegment);
	return new Map(
		each.map((id) => {
			const leaf = leafSegment(id);
			return [id, leaves.filter((l) => l === leaf).length > 1 ? pathInWarehouse(id) : leaf];
		}),
	);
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

const PROJECT_PAGES = Object.keys(PROJECT_ROUTES) as ProjectPage[];

/** Whether a route is about warehouses, namespaces or tables: a project's list of them, or the page of one. */
export function inCatalog(routeId: string | null): boolean {
	if (routeId === null) return false;
	return routeId in OBJECT_PAGES || PROJECT_LISTS.some((list) => PROJECT_ROUTES[list] === routeId);
}

/** One crumb per level of `id`, the last the object itself. */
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
 * The breadcrumb of a project's or a catalog object's page, from the project or, for the warehouse no
 * project owns, from Estate. `null` for any other route, whose breadcrumb is its own path.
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
	const own = PROJECT_PAGES.find((name) => PROJECT_ROUTES[name] === routeId);
	if (own === 'overview') return [root];
	if (own !== undefined) {
		const href = projectHref(project, own);
		return [root, { id: href, label: PROJECT_PAGE_NAMES[own], href, page: true }];
	}
	if (object === undefined || !id) return [root];
	return [root, ...levels(project, id, object.table)];
}
