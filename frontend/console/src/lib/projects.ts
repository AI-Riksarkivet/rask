/**
 * The projects a reader can reach (ADR 0236), the one answer `/`, the picker at `/projects` and the
 * sidebar's switcher all read: those `GET /management/v1/projects` answers (their memberships, or every
 * project to an estate observer), their memberships as `/management/v1/me` names them, and the project
 * of every warehouse `GET /management/v1/warehouses` lists for them, which is how a reader granted a
 * table or a namespace inside a project they are no member of reaches it. Each is the catalog's own
 * answer within the reader's grants; reading them here decides only what the console offers.
 *
 * A listing that failed is said, never read as empty: a reader shown "no project" while the catalog
 * did not answer would be told something nobody knows.
 */
import type { ApiResult } from '#lib/api/client.ts';
import type { Me } from '#lib/api/me.ts';
import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
import { fetchVisibleProjects } from '#lib/remote/warehouses.api.ts';

/** One project the reader can reach: their role in it (null: reached by a grant or as an estate
 *  observer) and how many of its warehouses they can see, when a listing said. */
export type ReachableProject = {
	project: string;
	role: 'admin' | 'member' | null;
	warehouses: number | null;
};

/** A listing the answer relies on that did not answer, and why, in words. */
export type FailedListing = { listing: string; reason: string };

/** Where the reachable projects stand: still being read, or read, with every listing that failed. */
export type Reachable =
	| { kind: 'pending' }
	| { kind: 'read'; projects: ReachableProject[]; failed: FailedListing[] };

type Listing = ApiResult<readonly { project: string; warehouses?: readonly unknown[] }[]>;

/** Why a listing did not answer, in words, with the status a reader can quote. */
export function failedInWords(failure: { status: number; detail: string }): string {
	if (failure.status === 0) return 'the catalog could not be reached';
	const words: Readonly<Record<number, string>> = {
		401: 'you are not signed in',
		403: 'the catalog refused it',
		404: 'the catalog has no such listing',
		429: 'the catalog is busy',
		502: 'the catalog could not be reached through the gateway',
		503: 'the catalog is unavailable',
		504: 'the catalog did not answer in time',
	};
	const said =
		words[failure.status] ?? (failure.status >= 500 ? 'the catalog failed' : 'it was refused');
	return `${said} (HTTP ${failure.status})`;
}

/** The projects `me` can reach, from the two listings as they stand (undefined: still out). */
export function reachableProjects(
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

/** The two listings the answer is read from, held through their one declaration each, and the
 *  answer as they stand. `retry` reads both again. */
export function readReachable(me: Me): { readonly state: Reachable; retry: () => void } {
	const visible = fetchVisibleProjects();
	const warehouses = fetchWarehouses();
	// A read that threw (rather than answering a failure) has no answer to show: it is said as a
	// catalog that could not be reached, never waited on for ever.
	const settled = <T>(read: { current: T | undefined; error: unknown }) =>
		read.current ??
		(read.error === undefined ? undefined : { ok: false as const, status: 0, detail: '' });
	return {
		get state() {
			return reachableProjects(me, settled(visible), settled(warehouses));
		},
		retry: () => {
			void visible.refresh();
			void warehouses.refresh();
		},
	};
}
