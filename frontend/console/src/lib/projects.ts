/**
 * The projects a reader can reach: those the catalog lists for them, which are all that hold something they may see, and
 * their memberships. A listing that failed is reported, never read as empty.
 */
import type { Me } from '#lib/api/me.ts';
import { failedInWords } from '#lib/failed-in-words.ts';
import { plural } from '#lib/plural.ts';
import { fetchVisibleProjects } from '#lib/remote/warehouses.api.ts';

/** `role` is null when the reader reaches the project by a grant or as an estate observer; `warehouses`
 *  counts those they can see, null when the listing did not say. */
export type ReachableProject = {
	project: string;
	role: 'admin' | 'member' | null;
	warehouses: number | null;
};

/** How many warehouses a project has, as `2 warehouses`. */
export const warehousesInWords = (n: number): string =>
	n === 0 ? 'No warehouse yet' : plural(n, 'warehouse');

export type Reachable =
	| { kind: 'pending' }
	/** `failed` says why the listing did not answer, and `projects` are the memberships alone then. */
	| { kind: 'read'; projects: ReachableProject[]; failed: string | null };

/** The projects `me` can reach as the listing answers; `retry` reads it again. */
export function readReachable(me: Me): { readonly state: Reachable; retry: () => Promise<void> } {
	const read = fetchVisibleProjects();
	return {
		get state(): Reachable {
			// A read that threw has no answer: said as unreachable, or the page would wait for ever.
			const listing =
				read.current ??
				(read.error === undefined ? null : { ok: false as const, status: 0, detail: '' });
			if (listing === null) return { kind: 'pending' };
			const roleOf = new Map(me.projects.map((p) => [p.project, p.role]));
			const listed = new Map(
				(listing.ok ? listing.data : []).map((p) => [p.project, p.warehouses.length]),
			);
			const projects = [...new Set([...roleOf.keys(), ...listed.keys()])]
				.sort((a, b) => a.localeCompare(b))
				.map((project): ReachableProject => ({
					project,
					role: roleOf.get(project) ?? null,
					warehouses: listed.get(project) ?? null,
				}));
			return { kind: 'read', projects, failed: listing.ok ? null : failedInWords(listing) };
		},
		retry: async () => void (await read.refresh()),
	};
}
