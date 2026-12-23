/** The changes as a list: what is told once, which object still has a page, and which changes are one line. */
import { DELIMITER, warehouseOf } from '#lib/api/identifiers.ts';
import type { Change, Thing } from './change.ts';

/** What a thing is ended by, for a role its id: a change that gives something to a role does not name it. */
const placeOf = ({ kind, ref, page }: Thing): string => (kind === 'role' ? ref : `${kind}:${page}`);

/** The places whose end takes a thing's page with it, itself included. */
function placesOf(it: Thing): string[] {
	const { kind, page, project } = it;
	const within = project === null ? [] : [`project:${project}`];
	if (page === null) return within;
	if (kind !== 'table' && kind !== 'namespace') return [placeOf(it), ...within];
	const segments = page.split(DELIMITER);
	const above = segments
		.slice(1, kind === 'table' ? -1 : undefined)
		.map((_, i) => `namespace:${segments.slice(0, i + 2).join(DELIMITER)}`);
	return [
		`warehouse:${warehouseOf(page)}`,
		...above,
		...(kind === 'table' ? [`table:${page}`] : []),
		...within,
	];
}

/**
 * The changes newest first, each once: without one that only follows from another of them, or that another tells too.
 * What a later change ended has no page, and neither has what lay in it. A renamed object has the page of its name today.
 */
export function settled(changes: readonly Change[]): Change[] {
	const told = new Set(changes.map((c) => c.told));
	const names = new Map<string, string>();
	const ended = new Set<string>();
	const paged = (it: Thing): Thing => {
		const now = names.get(it.ref) ?? it.name;
		const today = { ...it, name: it.name ?? now, page: it.kind === 'role' ? it.ref : now };
		return placesOf(today).some((place) => ended.has(place)) ? { ...today, page: null } : today;
	};
	const once = new Set<string>();
	return changes
		.toSorted((a, b) => b.at - a.at)
		.flatMap((c) => {
			const parts = [c.of, c.within, ...c.detail].filter(
				(p): p is Thing => p !== null && typeof p !== 'string' && 'ref' in p,
			);
			// The newest name comes last where a change names an object twice, as a rename does.
			for (const { ref, name } of parts.toReversed())
				if (name !== null && !names.has(ref)) names.set(ref, name);
			if (c.ends) ended.add(placeOf({ ...c.of, page: names.get(c.of.ref) ?? c.of.name }));
			if (once.has(c.key) || c.follows.some((cause) => told.has(cause))) return [];
			once.add(c.key);
			return [
				{
					...c,
					of: paged(c.of),
					within: c.within && paged(c.within),
					detail: c.detail.map((p) => (typeof p !== 'string' && 'ref' in p ? paged(p) : p)),
				},
			];
		});
}

/** One line: a change, or several alike, newest first. */
export type Line = { newest: Change; changes: Change[] };

/** The longest pause between two changes of one line. */
const PAUSE_MS = 10 * 60_000;

const actorKey = ({ actor }: Change): string =>
	typeof actor === 'string' ? actor : `key ${actor.key}`;

export const dayOf = (at: number): number => new Date(at).setHours(0, 0, 0, 0);

/**
 * The lines of `changes`, which are newest first. Changes of one act by one actor in one place are one line, each within
 * ten minutes of the next, also when something else happened between them. A line stays within a day of the reader's, so
 * that each day's count is of its own changes.
 */
export function linesOf(changes: readonly Change[]): Line[] {
	const lines: Line[] = [];
	const open = new Map<string, Line>();
	for (const c of changes) {
		const alike = JSON.stringify([actorKey(c), c.act, c.within?.ref, dayOf(c.at)]);
		const line = open.get(alike);
		const last = line?.changes.at(-1);
		if (line !== undefined && last !== undefined && last.at - c.at <= PAUSE_MS) {
			line.changes.push(c);
			continue;
		}
		const next = { newest: c, changes: [c] };
		open.set(alike, next);
		lines.push(next);
	}
	return lines;
}
