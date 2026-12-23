import { DELIMITER, namespacesAbove, warehouseOf } from '#lib/api/identifiers.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import type { GrantKind } from '#lib/data/namespace.ts';
import { formatZoned } from '@ui-kit/core/utils';

/** An object a grant can be held on: the object itself, or a container above it. */
export type Level = { kind: GrantKind; id: string };

/** The object and the containers its id names, nearest first. The project is not among them, since only the
 *  warehouse's record names it. */
export function levelsOf(kind: GrantKind, id: string): Level[] {
	if (kind === 'project' || kind === 'warehouse') return [{ kind, id }];
	const levels: Level[] = [
		{ kind, id },
		...namespacesAbove(id).map((above): Level => ({ kind: 'namespace', id: above })),
	];
	if (id.includes(DELIMITER)) levels.push({ kind: 'warehouse', id: warehouseOf(id) });
	return levels;
}

export const levelName = (level: Level): string =>
	level.kind === 'project' ? level.id : catalogPath(level.id);

/** When a time-limited grant ends, in words; `null` for a permanent one. */
export function endsInWords(expiresAt: string | null | undefined, now: number): string | null {
	if (!expiresAt) return null;
	const at = Date.parse(expiresAt);
	return `${at <= now ? 'ended' : 'until'} ${formatZoned(at)}`;
}

/** Why a read of a level failed. A 403 and a 404 read the same, so a hidden object's existence is not told. */
export function refusalReason(status: number, detail: string): string {
	if (status === 403 || status === 404) return 'not visible to you';
	if (status === 401) return 'sign in to see it';
	if (status === 406) return 'this estate runs with authorization off, so no grant is kept';
	if (status === 0) return 'the catalog did not answer';
	return `HTTP ${status}${detail ? `: ${detail}` : ''}`;
}
