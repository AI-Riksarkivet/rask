/**
 * The levels a grant on a catalog object can be held at: the object itself, then each container above
 * it, nearest first. A table's or a namespace's containers are read off its id (every segment but the
 * last names its parent namespace, and the first segment is its warehouse, ADR 0206); a warehouse's
 * project is the one its record names, so the caller appends it once that record is read.
 */
import { DELIMITER } from '#lib/api/identifiers.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import type { GrantKind } from '#lib/data/namespace.ts';

export type Level = { kind: GrantKind; id: string };

/** The object and the containers its id names, nearest first; the project is not among them. */
export function levelsOf(kind: GrantKind, id: string): Level[] {
	if (kind === 'project' || kind === 'warehouse') return [{ kind, id }];
	const segments = id.split(DELIMITER);
	const levels: Level[] = [{ kind, id }];
	for (let n = segments.length - 1; n >= 2; n--) {
		levels.push({ kind: 'namespace', id: segments.slice(0, n).join(DELIMITER) });
	}
	if (segments.length > 1) levels.push({ kind: 'warehouse', id: segments[0] ?? id });
	return levels;
}

/** The level's name as a reader reads it: a catalog object by its path, a project by its id. */
export const levelName = (level: Level): string =>
	level.kind === 'project' ? level.id : catalogPath(level.id);

/** Why a read of a level was refused or failed, in words. A 403 and a 404 read the same: the catalog
 *  keeps to itself whether a hidden object exists. */
export function refusalReason(status: number, detail: string): string {
	if (status === 403 || status === 404) return 'not visible to you';
	if (status === 401) return 'sign in to see it';
	if (status === 406) return 'this estate runs with authorization off, so no grant is kept';
	if (status === 0) return 'the catalog did not answer';
	return `HTTP ${status}${detail ? `: ${detail}` : ''}`;
}
