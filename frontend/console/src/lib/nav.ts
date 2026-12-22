import {
	Activity,
	FolderKanban,
	IdCard,
	House,
	LayoutDashboard,
	Radio,
	ShieldCheck,
	UserRound,
	Users,
	Warehouse,
} from '@lucide/svelte';
import type { Snippet } from 'svelte';
import type { PageNav, PageNavGroup, PageNavLeaf } from '#lib/shell/index.ts';
import type { Me } from '#lib/api/me.ts';
import { exact, norm, seg, under } from '#lib/nav-match.ts';
import { warehouseOf } from '#lib/api/identifiers.ts';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import { projectHref, warehouseHref } from '#lib/scope.ts';
import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';

/**
 * The console's one navigation. Which project is open is read off the URL alone (ADR 0236).
 *
 * It decides only what the sidebar shows; the route guards and the catalog refuse what the caller may not
 * do. A row the caller may not open is shown disabled, saying who may, so they know whom to ask.
 */

/** The heading `/` gives a reader who belongs to no project. */
export const NO_PROJECT_PAGE = 'No project yet';

/** Named for its crumb; the switcher opens it, so it is no sidebar row. */
const PROJECTS: PageNavLeaf = {
	title: 'Projects',
	href: '/projects',
	match: exact('/projects'),
	icon: FolderKanban,
};

const ESTATE: PageNavLeaf[] = [
	{
		title: 'Users & roles',
		href: '/settings/access',
		match: seg('/settings/access'),
		icon: Users,
	},
	{ title: 'Events', href: '/admin/events', match: seg('/admin/events'), icon: Radio },
];

const WORKBENCH: PageNavLeaf = {
	title: 'Workbench',
	href: '/workbench',
	match: seg('/workbench'),
	icon: LayoutDashboard,
};

/** The row disabled with `reason`, and without its sub-routes, so it links to none of them. */
function refused(leaf: PageNavLeaf, reason: string): PageNavLeaf {
	return {
		title: leaf.title,
		href: leaf.href,
		match: leaf.match,
		icon: leaf.icon,
		unavailable: reason,
	};
}

/** The first path segment (`admin`, `projects`, `workbench`), which decides the canvas layout. */
export function areaOf(pathname: string): string {
	return pathname.split('/').filter(Boolean)[0] ?? '';
}

/** Whether a path is the page of the estate's warehouse `id`, or of a namespace or table in it. */
function inEstateWarehouse(id: string): (p: string) => boolean {
	const own = norm(warehouseHref(null, id));
	return (p) => {
		const path = norm(p);
		if (path === own) return true;
		const object = /^\/estate\/(?:namespaces|tables)\/([^/]+)$/.exec(path)?.[1];
		return object !== undefined && warehouseOf(decodeURIComponent(object)) === id;
	};
}

function projectRows(project: string, tree: Snippet): PageNavLeaf[] {
	const base = projectHref(project);
	return [
		{ title: PROJECT_PAGE_NAMES.overview, href: base, match: exact(base), icon: House },
		{
			title: PROJECT_PAGE_NAMES.warehouses,
			href: projectHref(project, 'warehouses'),
			match: under(
				projectHref(project, 'warehouses'),
				projectHref(project, 'namespaces'),
				projectHref(project, 'tables'),
			),
			icon: Warehouse,
			below: tree,
		},
		{
			title: PROJECT_PAGE_NAMES.members,
			href: projectHref(project, 'members'),
			match: seg(projectHref(project, 'members')),
			icon: UserRound,
		},
		{
			title: PROJECT_PAGE_NAMES.roles,
			href: projectHref(project, 'roles'),
			match: seg(projectHref(project, 'roles')),
			icon: IdCard,
		},
		{
			title: PROJECT_PAGE_NAMES.access,
			href: projectHref(project, 'access'),
			match: seg(projectHref(project, 'access')),
			icon: ShieldCheck,
		},
		{
			title: PROJECT_PAGE_NAMES.activity,
			href: projectHref(project, 'activity'),
			match: seg(projectHref(project, 'activity')),
			icon: Activity,
		},
	];
}

/**
 * The sidebar for `me` (null: signed out or unresolved) with `project` open (null: none in the URL).
 * `estateWarehouses` are the ids of the warehouses no project owns; `tree` draws the project's warehouses,
 * which stand beneath their row where the sidebar is a sheet.
 */
export function consoleSidebar(
	me: Me | null,
	project: string | null,
	parts: { tree: Snippet; estateWarehouses: readonly string[] },
): PageNav {
	const admin = isEstateAdmin(me);
	const denial = me
		? 'Only estate admins can open this.'
		: 'Sign in to see whether you can open this.';
	const estateWarehouseRows: PageNavLeaf[] = parts.estateWarehouses.map((id) => ({
		title: id,
		href: warehouseHref(null, id),
		match: inEstateWarehouse(id),
		icon: Warehouse,
	}));
	const estate: PageNavGroup = {
		label: 'Estate',
		items: admin
			? [...ESTATE, ...estateWarehouseRows]
			: ESTATE.map((leaf) => refused(leaf, denial)),
	};
	return {
		groups: [...(project === null ? [] : [{ items: projectRows(project, parts.tree) }]), estate],
		footer: { items: [WORKBENCH] },
	};
}

/** The name of each page outside a project, for its crumb. `#lib/catalog-trail.ts` names a project's. */
export const PAGE_NAMES: ReadonlyMap<string, string> = new Map(
	[PROJECTS, ...ESTATE, WORKBENCH].map((leaf): [string, string] => [leaf.href, leaf.title]),
);

/** The paths that are no page, with the sidebar group whose name their plain crumb shows. */
export const GROUP_NAMES: ReadonlyMap<string, string> = new Map([
	['/admin', 'Estate'],
	['/estate', 'Estate'],
	['/settings', 'Estate'],
]);
