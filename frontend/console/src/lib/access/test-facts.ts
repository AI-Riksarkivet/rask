/** Builds the facts that the tests of the rules and of their words judge. */
import type { AccessFacts, StoredGrant } from './ways.ts';

export const NOW = Date.parse('2026-12-23T08:00:00Z');

export const grant = (
	at: number,
	subject: string,
	rung: string,
	more: Partial<StoredGrant> = {},
): StoredGrant => ({
	at,
	subject,
	rung,
	since: null,
	expiresAt: null,
	declared: false,
	...more,
});

const TABLE: AccessFacts['levels'] = [
	{ kind: 'table', id: 'wh$ns$t' },
	{ kind: 'namespace', id: 'wh$ns' },
	{ kind: 'warehouse', id: 'wh' },
	{ kind: 'project', id: 'acme' },
];

type More = {
	on?: 'table' | 'namespace' | 'warehouse' | 'project';
	/** Who is in each role; `null` when that cannot be read. */
	roles?: Record<string, readonly string[] | null>;
	/** The levels under managed access, 0 for the object itself. */
	managed?: readonly number[];
};

/** The facts about one object of project `acme`, with a role called by its id. */
export function facts(
	grants: StoredGrant[],
	{ on = 'table', roles = {}, managed = [] }: More = {},
): AccessFacts {
	const levels = TABLE.slice(TABLE.findIndex(({ kind }) => kind === on));
	return {
		levels,
		grants,
		roles: new Map(Object.entries(roles).map(([role, members]) => [role, { name: role, members }])),
		managed: levels.map((_, at) => managed.includes(at)),
	};
}
