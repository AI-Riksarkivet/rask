import { DELIMITER, namespacesAbove, warehouseOf } from '#lib/api/identifiers.ts';
import { capitalised } from '#lib/capitalised.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import type { GrantKind } from '#lib/data/namespace.ts';
import { formatZoned } from '@ui-kit/core/utils';

/** An object a grant can be held on: the object itself, or a container above it. */
export type Level = { kind: GrantKind; id: string };

/** Any object of the authorization model, by its type there and its catalog id. */
export type Place = { kind: string; id: string };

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

/** From the widest object to the narrowest; any other kind comes last. */
const WIDEST_FIRST = ['estate', 'project', 'role', 'warehouse', 'namespace', 'table'];
export const kindRank = (kind: string): number => {
	const at = WIDEST_FIRST.indexOf(kind);
	return at < 0 ? WIDEST_FIRST.length : at;
};

export const levelName = ({ kind, id }: Place): string =>
	kind === 'warehouse' || kind === 'namespace' || kind === 'table' ? catalogPath(id) : id;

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

/** Text with its full stop, which a detail from the catalog may have already. */
export const asSentence = (text: string): string => `${text}${/[.!?]$/.test(text) ? '' : '.'}`;

/** Why the store's own doors refuse a write. */
export const ADMINS_ONLY = 'only an estate admin may change a grant here';

/** What a page says when the catalog did not give a level, or did not take one back. A write without an answer may have
 *  been done. */
export function notDone(
	level: string,
	what: 'given' | 'taken back',
	{ status, detail }: { status: number; detail: string },
	/** Why the reader may not, which the catalog does not tell. */
	refused: string,
): string {
	if (status === 0)
		return `Whether ${level} was ${what} is not confirmed, because the catalog did not answer.`;
	const why =
		status === 403 || status === 404
			? refused
			: status === 400 || status === 409
				? detail
				: refusalReason(status, detail);
	return asSentence(`${capitalised(level)} was not ${what}: ${why}`);
}
