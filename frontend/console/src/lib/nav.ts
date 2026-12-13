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
 * The console's one navigation (ADR 0236): the open project's pages, the estate's pages for an estate
 * admin, and the workbench at the foot. Which project is open is the URL alone; the switcher above the
 * rows (`#lib/sidebar/ProjectSwitcher.svelte`) moves between them and opens the picker (`/projects`),
 * so the picker has no row of its own.
 *
 * Who may do what is the catalog's: each route's own guard and each door refuse what the caller may
 * not do. What this decides is only what the rail SHOWS, and it shows a row the caller may not open
 * as disabled with who may open it, never hidden: a missing row reads as a product without the
 * feature, while a disabled one says whom to ask.
 */

/** The heading `/` gives a reader every answered listing places in no project. `/` names no crumb: it
 *  is no page of its own, only the way into the reader's project, and what it says depends on the
 *  listings (pending, failed, or no project). */
export const NO_PROJECT_PAGE = 'No project yet';

/** The picker's name for its crumb. The switcher's "All projects" opens it, so it is no sidebar row. */
const PROJECTS: PageNavLeaf = {
	title: 'Projects',
	href: '/projects',
	match: exact('/projects'),
	icon: FolderKanban,
};

/** The estate's pages, behind the estate-admin door. */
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

/** A row the caller may not open: shown, disabled with `reason`, and without its sub-routes, so
 *  showing it hands out none of them. */
function refused(leaf: PageNavLeaf, reason: string): PageNavLeaf {
	return {
		title: leaf.title,
		href: leaf.href,
		match: leaf.match,
		icon: leaf.icon,
		unavailable: reason,
	};
}

/** The first path segment — `admin`, `projects`, `workbench`, … — which decides the canvas layout. */
export function areaOf(pathname: string): string {
	return pathname.split('/').filter(Boolean)[0] ?? '';
}

/** Whether a path is a page of the estate's own warehouse `id`: the warehouse, or a namespace or table
 *  in it (every id opens with its warehouse's). */
function inEstateWarehouse(id: string): (p: string) => boolean {
	const own = norm(warehouseHref(null, id));
	return (p) => {
		const path = norm(p);
		if (path === own) return true;
		const object = /^\/estate\/(?:namespaces|tables)\/([^/]+)$/.exec(path)?.[1];
		return object !== undefined && warehouseOf(decodeURIComponent(object)) === id;
	};
}

/** The open project's rows: its Overview, its warehouses as a tree the app draws (`warehouses`), its
 *  Members, its Roles, its Access and its Activity. */
function projectRows(project: string, warehouses: Snippet): PageNavLeaf[] {
	const base = projectHref(project);
	return [
		{ title: PROJECT_PAGE_NAMES.overview, href: base, match: exact(base), icon: House },
		{
			title: PROJECT_PAGE_NAMES.warehouses,
			href: base,
			match: under(`${base}/warehouses`, `${base}/namespaces`, `${base}/tables`),
			icon: Warehouse,
			render: warehouses,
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
 * The sidebar for `me`, the resolved `/management/v1/me` (null: signed out or unresolved), with
 * `project` open (null: no project in the URL). `estateWarehouses` are the warehouses no project owns
 * (the estate's own), each a row of the Estate group; `warehouses` draws the project's warehouse tree.
 * An estate admin gets the Estate rows live; anyone else gets them disabled with the reason.
 */
export function consoleSidebar(
	me: Me | null,
	project: string | null,
	parts: { warehouses: Snippet; estateWarehouses: readonly string[] },
): PageNav {
	const admin = isEstateAdmin(me);
	// Plain words, printed under the rows it disables: who may open them. The route's own 403 page
	// names the relation for whoever grants it. An unresolved identity is told to sign in instead:
	// saying who may open a page to someone the console cannot identify is no advice.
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
		groups: [
			...(project === null ? [] : [{ items: projectRows(project, parts.warehouses) }]),
			estate,
		],
		footer: { items: [WORKBENCH] },
	};
}

/**
 * Every path outside a project that is a page of its own, with the name the sidebar gives it, for the
 * breadcrumb: one name per page across the sidebar, the crumb, the h1 and the title. A group (`/admin`)
 * is no page, so its crumb is plain text. The same for every reader: naming a page discloses nothing
 * the sidebar does not. A project's pages are named by `#lib/catalog-trail.ts`.
 */
export const PAGE_NAMES: ReadonlyMap<string, string> = new Map(
	[PROJECTS, ...ESTATE, WORKBENCH].map((leaf): [string, string] => [leaf.href, leaf.title]),
);

/** The paths that name a group of pages, with the sidebar group's name, for the breadcrumb's plain
 *  crumb: `/admin`, `/estate` and `/settings` are of the Estate group, as the sidebar groups them. */
export const GROUP_NAMES: ReadonlyMap<string, string> = new Map([
	['/admin', 'Estate'],
	['/estate', 'Estate'],
	['/settings', 'Estate'],
]);
