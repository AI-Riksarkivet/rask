/**
 * The projects a reader can reach: those the catalog lists for them, their memberships, and the project of
 * every warehouse they can see, which is how a reader granted one table in a project they are no member of
 * reaches it. A listing that failed is reported, never read as empty.
 */
import type { ApiResult } from '#lib/api/client.ts';
import type { Me } from '#lib/api/me.ts';
import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
import { failedInWords } from '#lib/failed-in-words.ts';
import { plural } from '#lib/plural.ts';
import { fetchVisibleProjects } from '#lib/remote/warehouses.api.ts';

/** `role` is null when the reader reaches the project by a grant or as an estate observer; `warehouses`
 *  counts those they can see, null when no listing said. */
export type ReachableProject = {
	project: string;
	role: 'admin' | 'member' | null;
	warehouses: number | null;
};

/** How many warehouses a project has, as `2 warehouses`. */
export const warehousesInWords = (n: number): string =>
	n === 0 ? 'No warehouse yet' : plural(n, 'warehouse');

/** A listing that did not answer, and why, in words. */
export type FailedListing = { listing: string; reason: string };

export type Reachable =
	| { kind: 'pending' }
	| { kind: 'read'; projects: ReachableProject[]; failed: FailedListing[] };

type Listing = ApiResult<readonly { project: string; warehouses?: readonly unknown[] }[]>;

/** The projects `me` can reach, from the two listings as they stand (undefined: still out). */
function reachableProjects(
	me: Me,
	visible: Listing | undefined,
	warehouses: ApiResult<readonly { project: string }[]> | undefined,
): Reachable {
	if (visible === undefined || warehouses === undefined) return { kind: 'pending' };
	const failed: FailedListing[] = [];
	if (!visible.ok) failed.push({ listing: 'projects', reason: failedInWords(visible) });
	if (!warehouses.ok) failed.push({ listing: 'warehouses', reason: failedInWords(warehouses) });

	const roleOf = new Map(me.projects.map((p) => [p.project, p.role]));
	const listed = new Map(
		(visible.ok ? visible.data : []).map((p) => [p.project, p.warehouses?.length ?? null]),
	);
	const counted = new Map<string, number>();
	for (const w of warehouses.ok ? warehouses.data : []) {
		counted.set(w.project, (counted.get(w.project) ?? 0) + 1);
	}
	const names = new Set([...roleOf.keys(), ...listed.keys(), ...counted.keys()]);
	const projects = [...names]
		.sort((a, b) => a.localeCompare(b))
		.map((project): ReachableProject => ({
			project,
			role: roleOf.get(project) ?? null,
			warehouses: listed.get(project) ?? counted.get(project) ?? null,
		}));
	return { kind: 'read', projects, failed };
}

/** The reachable projects as the listings answer; `retry` reads both again. */
export function readReachable(me: Me): { readonly state: Reachable; retry: () => Promise<void> } {
	const visible = fetchVisibleProjects();
	const warehouses = fetchWarehouses();
	// A read that threw has no answer: said as unreachable, or the page would wait for ever.
	const settled = <T>(read: { current: T | undefined; error: unknown }) =>
		read.current ??
		(read.error === undefined ? undefined : { ok: false as const, status: 0, detail: '' });
	return {
		get state() {
			return reachableProjects(me, settled(visible), settled(warehouses));
		},
		retry: async () => {
			await Promise.all([visible.refresh(), warehouses.refresh()]);
		},
	};
}
