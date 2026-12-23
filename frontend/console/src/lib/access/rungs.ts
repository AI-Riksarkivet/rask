/** The access levels a grant can give, as the console names and offers them. */
import { capitalised } from '#lib/capitalised.ts';
import type { GrantKind } from '#lib/data/namespace.ts';

/** What a person who holds a level is called. A level that is not here is called by its stored name. */
const NOUNS: Readonly<Record<string, string>> = {
	manage_grants: 'grant manager',
	pass_grants: 'access delegate',
	security_admin: 'security admin',
	role_creator: 'role creator',
	maintenance: 'maintenance account',
};

/** `manage_grants` reads `grant manager`. */
export const rungNoun = (rung: string): string => NOUNS[rung] ?? rung.replaceAll('_', ' ');

/** `a writer`, `an owner`. */
export function aRung(rung: string): string {
	const noun = rungNoun(rung);
	return `${/^[aeiou]/.test(noun) ? 'an' : 'a'} ${noun}`;
}

/** `Owner`, or `Grant manager (manage_grants)` where the stored name says something else. */
export function rungLabel(rung: string): string {
	const noun = rungNoun(rung);
	return noun === rung ? capitalised(noun) : `${capitalised(noun)} (${rung})`;
}

/** One level the Give access dialog offers. */
export type Offer = {
	/** Names the choice. */
	value: string;
	label: string;
	/** What it lets its holder do, on this kind of object. */
	does: string;
	/** What it grants, in the order it is granted. */
	rungs: readonly string[];
	/** One of the levels most people need, which the dialog shows first. */
	common: boolean;
};

const offer = (rung: string, does: string, common = false): Offer => ({
	value: rung,
	label: rungLabel(rung),
	does,
	rungs: [rung],
	common,
});

// `classifier` and `tagger` alone do not let their holder see the object, so each is given with `describer`. That goes
// first, so that a failure half-way leaves nobody with a level they cannot use.
const withDescriber = (rung: string, does: string): Offer => ({
	...offer(rung, does),
	rungs: ['describer', rung],
});

// Lowest first: each level holds what the ones before it hold.
const ladder = (it: string, manage: string): readonly Offer[] => [
	offer('describer', `Sees ${it}. Reads no data.`, true),
	offer('reader', `Sees and reads ${it}.`, true),
	offer('writer', 'Also adds, changes and deletes rows.', true),
	offer('modifier', `Also ${manage}.`, true),
	offer('owner', 'All of this, and gives access to others.', true),
];

const CREATOR = offer('creator', 'Makes namespaces and tables here. Reads no other table.');
const CLASSIFIER = withDescriber('classifier', 'Sees it and classifies columns. Reads no data.');
const TAGGER = withDescriber('tagger', 'Sees it and moves version tags. Reads no data.');
const MAINTAINER = offer(
	'maintainer',
	'Compacts tables and updates indexes. Removes no old version, and does not see the object.',
);
const DECIDER = offer('decider', 'For a service account: asks what others may do here.');
const GIVING: readonly Offer[] = [
	offer('pass_grants', 'Gives others the levels they hold themselves, except owner.'),
	offer('manage_grants', 'Gives and takes back any level. Reads nothing.'),
];

/** The levels the catalog's grant door takes on each kind of object. A project's admins and members are given at its
 *  Members page. */
export const OFFERS: Readonly<Record<GrantKind, readonly Offer[]>> = {
	table: [
		...ladder('it', 'renames, restores, labels, maintains and drops it'),
		MAINTAINER,
		CLASSIFIER,
		TAGGER,
		...GIVING,
	],
	namespace: [
		...ladder(
			'it and everything in it',
			'renames, labels, maintains and drops it and what is in it',
		),
		CREATOR,
		MAINTAINER,
		CLASSIFIER,
		TAGGER,
		...GIVING,
	],
	warehouse: [
		// Deleting a warehouse takes an admin of its project.
		...ladder(
			'it and everything in it',
			'renames, labels, maintains and drops what is in it, not the warehouse',
		),
		CREATOR,
		offer(
			'registrar',
			'Registers files already in the bucket as tables, in a namespace they may modify.',
		),
		MAINTAINER,
		CLASSIFIER,
		TAGGER,
		DECIDER,
		...GIVING,
	],
	project: [
		offer('describer', 'Sees every warehouse of the project. Reads no data.', true),
		offer(
			'modifier',
			'Reads, writes, changes and drops everything in its warehouses, not the warehouses.',
			true,
		),
		offer(
			'security_admin',
			'Manages its roles, names deciders and takes back grants on it. Reads no data.',
			true,
		),
		offer('role_creator', 'Makes roles. Does not choose who is in them.', true),
		{ ...DECIDER, common: true },
	],
};

/** Whether the object's own access doors take the level back. They refuse a project's admins and members, whose door is
 *  its Members page, and the lakehouse's own maintenance account. */
export const takenBackHere = (kind: GrantKind, rung: string): boolean =>
	OFFERS[kind].some((o) => o.rungs.includes(rung));
