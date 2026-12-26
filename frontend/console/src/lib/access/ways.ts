/**
 * Who can do what on an object, and through which grants. What a person can do is what the catalog lists for each action;
 * through what is read off the stored grants, by what the authorization model lets each level give (`model.fga`).
 */
import type { GrantKind } from '#lib/data/namespace.ts';
import { roleIdOf } from '#lib/remote/people.api.ts';
import type { Place } from './levels.ts';

/** What an Access page has a column for, from the least to the most. */
export const ABILITIES = ['see', 'read', 'write', 'manage', 'maintain', 'give'] as const;
export type Ability = (typeof ABILITIES)[number];

/** What else a level can let its holder do. */
export const RIGHTS = [
	'create',
	'register',
	'tag',
	'classify',
	'decide',
	'make_roles',
	'manage_roles',
] as const;
export type Right = (typeof RIGHTS)[number];

export type Power = Ability | Right;
export const POWERS: readonly Power[] = [...ABILITIES, ...RIGHTS];

export type StoredGrant = {
	/** Where it is held, as an index into the object's levels: 0 is the object itself. */
	at: number;
	/** A principal key, or the people in a role as `role:<id>#assignee`. */
	subject: string;
	rung: string;
	since: string | null;
	/** When it ends, or ended; `null` for a permanent one. */
	expiresAt: string | null;
	/** Git declares it, so it is taken back there. */
	declared: boolean;
};

export type RoleFacts = {
	/** `null` when the reader may not read it. */
	name: string | null;
	/** Principal keys, and the roles in it as `role:<id>#assignee`; `null` when the reader may not read them. */
	members: readonly string[] | null;
};

export type AccessFacts = {
	/** The object, then each container above it, nearest first, its project last. */
	levels: readonly Place[];
	grants: readonly StoredGrant[];
	roles: ReadonlyMap<string, RoleFacts>;
	/** Whether each level is known to take the right to give access away from owners (managed access). */
	managed: readonly boolean[];
};

/** One reason why someone can act on the object. */
export type Way = {
	grant: StoredGrant;
	/** The roles that lead from the person to the grant, the one they are in first. Empty for a grant of their own. */
	roles: readonly string[];
	/** What it lets them do on the object. */
	gives: readonly Power[];
};

/** The action that stands for each power on each kind of object. Any `can_grant_*` stands for giving access, and a power
 *  left out means nothing on that kind. */
const TOLD_BY: Readonly<Record<GrantKind, Partial<Record<Power, string>>>> = {
	table: {
		see: 'can_get_metadata',
		read: 'can_read_data',
		write: 'can_write_data',
		manage: 'can_drop',
		maintain: 'can_maintain',
		tag: 'can_create_tag',
		classify: 'can_classify',
		decide: 'can_decide_access',
	},
	namespace: {
		see: 'can_get_metadata',
		read: 'can_be_notified',
		write: 'can_create_materialized_view',
		manage: 'can_delete',
		maintain: 'can_delete',
		create: 'can_create_table',
		tag: 'can_delete',
		classify: 'can_classify',
		decide: 'can_decide_access',
	},
	warehouse: {
		see: 'can_get_metadata',
		read: 'can_be_notified',
		write: 'can_create_materialized_view',
		// An owner's, for want of an action that every holder of these has.
		manage: 'can_skip_recovery_window',
		maintain: 'can_skip_recovery_window',
		create: 'can_create_table',
		register: 'can_register_table',
		tag: 'can_skip_recovery_window',
		classify: 'can_skip_recovery_window',
		decide: 'can_decide_access',
	},
	project: {
		see: 'can_get_metadata',
		read: 'can_administer',
		write: 'can_administer',
		manage: 'can_administer',
		maintain: 'can_administer',
		decide: 'can_decide_access',
		make_roles: 'can_create_role',
		manage_roles: 'can_revoke_grant',
	},
};

/** The powers that someone can have although the action above refuses them, which only the grants tell then. */
const TOLD_IN_PART: Readonly<Record<GrantKind, ReadonlySet<Power>>> = {
	table: new Set(),
	namespace: new Set(['maintain', 'tag']),
	warehouse: new Set(['manage', 'maintain', 'tag', 'classify']),
	project: new Set(['read', 'write', 'manage', 'maintain']),
};

const isGrantKind = (kind: string): kind is GrantKind => kind in TOLD_BY;

const WRITER: readonly Power[] = ['see', 'read', 'write', 'create'];
const MODIFIER: readonly Power[] = [...WRITER, 'manage', 'maintain', 'register', 'tag'];

/** What each level gives on the object it is held on, and on what is in it. */
const GIVES: Readonly<Record<string, readonly Power[]>> = {
	describer: ['see'],
	reader: ['see', 'read'],
	writer: WRITER,
	modifier: MODIFIER,
	owner: [...MODIFIER, 'classify', 'give'],
	admin: POWERS,
	creator: ['see', 'create'],
	registrar: ['register'],
	maintainer: ['maintain'],
	maintenance: ['maintain'],
	tagger: ['tag'],
	classifier: ['classify'],
	decider: ['decide'],
	manage_grants: ['give'],
	member: ['see'],
	security_admin: ['see', 'give', 'decide', 'make_roles', 'manage_roles'],
	role_creator: ['see', 'make_roles'],
};

/** What a level gives on the object it is held on alone. */
const ONLY_THERE: Readonly<Record<string, ReadonlySet<Power>>> = {
	member: new Set(['see']),
	security_admin: new Set(['see', 'give']),
	role_creator: new Set(['see']),
};

/** Whether an owner of the level may give access there. Managed access takes it from the owners below the level that
 *  switches it on, and, on a warehouse, from the warehouse's own. */
function ownerGives({ levels, managed }: AccessFacts, at: number): boolean {
	const from = levels[at]?.kind === 'warehouse' ? at : at + 1;
	return !managed.slice(from).includes(true);
}

function gives({ at, rung }: Pick<StoredGrant, 'at' | 'rung'>, facts: AccessFacts): Power[] {
	const kind = facts.levels[0]?.kind ?? '';
	return (GIVES[rung] ?? []).filter((power) => {
		if (at > 0 && ONLY_THERE[rung]?.has(power)) return false;
		if (power === 'give') return rung !== 'owner' || ownerGives(facts, at);
		// It lets its holder see a container, never a table made by someone else.
		if (rung === 'creator' && kind === 'table') return false;
		return !isGrantKind(kind) || power in TOLD_BY[kind];
	});
}

/** The roles that lead from the person to `role`, the one they are in first, or `null` when they are in none of them. */
export function rolesTo(
	person: string,
	role: string,
	roles: AccessFacts['roles'],
): string[] | null {
	const seen = new Set([role]);
	let paths = [[role]];
	while (paths.length > 0) {
		const deeper: string[][] = [];
		for (const path of paths) {
			const members = roles.get(path[0] ?? '')?.members ?? [];
			if (members.includes(person)) return path;
			for (const member of members) {
				const nested = roleIdOf(member);
				if (nested === null || seen.has(nested)) continue;
				seen.add(nested);
				deeper.push([nested, ...path]);
			}
		}
		paths = deeper;
	}
	return null;
}

/** The people in a role, through the roles in it too, and whether all of those could be read. */
export function peopleIn(
	role: string,
	roles: AccessFacts['roles'],
): { people: ReadonlySet<string>; whole: boolean } {
	const people = new Set<string>();
	const seen = new Set([role]);
	let whole = true;
	for (const next of seen) {
		const members = roles.get(next)?.members ?? null;
		whole &&= members !== null;
		for (const member of members ?? []) {
			const nested = roleIdOf(member);
			if (nested === null) people.add(member);
			else seen.add(nested);
		}
	}
	return { people, whole };
}

export const hasEnded = (grant: StoredGrant, now: number): boolean =>
	grant.expiresAt !== null && Date.parse(grant.expiresAt) <= now;

/** How many columns of an Access page the way fills. */
const columns = (way: Way): number => ABILITIES.filter((a) => way.gives.includes(a)).length;

/** The grants that reach the person, or the people of a role, the one that gives most first, and of equals the one held
 *  highest up. */
export function waysOf(person: string, facts: AccessFacts, now: number): Way[] {
	return facts.grants
		.filter((grant) => !hasEnded(grant, now))
		.flatMap((grant): Way[] => {
			const role = roleIdOf(grant.subject);
			const own = grant.subject === person;
			const roles = own ? [] : role === null ? null : rolesTo(person, role, facts.roles);
			return roles === null ? [] : [{ grant, roles, gives: gives(grant, facts) }];
		})
		.sort(
			(a, b) =>
				columns(b) - columns(a) ||
				b.gives.length - a.gives.length ||
				b.grant.at - a.grant.at ||
				a.roles.length - b.roles.length,
		);
}

/** What `pass_grants` does not let its holder give, though they have it. */
const NOT_PASSED_ON: ReadonlySet<Power> = new Set(['give', 'decide', 'make_roles', 'manage_roles']);

/** What the ways let someone do together. `pass_grants` gives only the levels its holder has, so it needs another. */
export function powersOf(ways: readonly Way[], facts: AccessFacts): Set<Power> {
	const can = new Set(ways.flatMap((way) => way.gives));
	if (
		ways.some(({ grant }) => grant.rung === 'pass_grants' && grant.at === 0) &&
		[...can].some((power) => !NOT_PASSED_ON.has(power)) &&
		ownerGives(facts, 0)
	)
		can.add('give');
	return can;
}

/** What someone can do with a grant of these levels on the object, beside the ways they have. */
export function givenBy(
	rungs: readonly string[],
	facts: AccessFacts,
	beside: readonly Way[] = [],
): Power[] {
	const given = rungs.map((rung): Way => {
		const grant = { at: 0, subject: '', rung, since: null, expiresAt: null, declared: false };
		return { grant, roles: [], gives: gives(grant, facts) };
	});
	const can = powersOf([...beside, ...given], facts);
	return POWERS.filter((p) => can.has(p));
}

/** Whether someone may do an action; `undefined` where the answer does not tell. */
type Holds = (action: string) => boolean | undefined;

/** What the catalog's own answer says of each power; one that it leaves open is absent. */
export function told(
	kind: GrantKind,
	holds: Holds,
	actions: readonly string[],
): Partial<Record<Power, boolean>> {
	const says: Partial<Record<Power, boolean>> = {};
	const giving = actions.filter((action) => action.startsWith('can_grant_')).map(holds);
	if (giving.includes(true)) says.give = true;
	else if (giving.length > 0 && !giving.includes(undefined)) says.give = false;
	for (const power of POWERS) {
		const action = TOLD_BY[kind][power];
		const yes = action === undefined ? undefined : holds(action);
		if (yes === true) says[power] = true;
		else if (yes === false && !TOLD_IN_PART[kind].has(power)) says[power] = false;
	}
	return says;
}

/** Who may do one action, as the catalog lists them. */
export type Listed = {
	/** Principal keys. */
	people: ReadonlySet<string>;
	/** The catalog cut the list short, so someone who is not on it may do it too. */
	cut: boolean;
};

export type Person = {
	/** A principal key. */
	key: string;
	can: ReadonlySet<Power>;
	/** The grants that let them do something here, and those made to them on the object itself. */
	ways: readonly Way[];
	/** Grants of their own on the object that have ended. */
	ended: readonly StoredGrant[];
};

/** The people the catalog lists for any action on the object, those a grant lets do something no action tells, and those
 *  who hold a grant on the object itself, even one that lets them do nothing. */
export function peopleOf(
	kind: GrantKind,
	holders: ReadonlyMap<string, Listed>,
	facts: AccessFacts,
	now: number,
): Person[] {
	const own = facts.grants.filter((g) => g.at === 0 && roleIdOf(g.subject) === null);
	const reached = facts.grants
		.filter((g) => !hasEnded(g, now) && gives(g, facts).length > 0)
		.flatMap((g) => {
			const role = roleIdOf(g.subject);
			return role === null ? [g.subject] : [...peopleIn(role, facts.roles).people];
		});
	const keys = new Set([
		...[...holders.values()].flatMap(({ people }) => [...people]),
		...reached,
		...own.map((g) => g.subject),
	]);
	const actions = [...holders.keys()];
	const registrarHidden = facts.grants.some((g) => {
		const role = roleIdOf(g.subject);
		return g.rung === 'registrar' && role !== null && !peopleIn(role, facts.roles).whole;
	});
	return [...keys].map((key): Person => {
		const says = told(
			kind,
			(action) => {
				const listed = holders.get(action);
				return listed?.people.has(key) === true || (listed?.cut === false ? false : undefined);
			},
			actions,
		);
		// A sentence about a way must not claim what the catalog denies.
		const ways = waysOf(key, facts, now)
			.map((way) => ({ ...way, gives: way.gives.filter((power) => says[power] !== false) }))
			.filter((way) => way.grant.at === 0 || way.gives.length > 0);
		const shown = powersOf(ways, facts);
		// On a warehouse only `registrar` and `modifier` register tables, so without the first it is the second.
		if (
			kind === 'warehouse' &&
			says.register === true &&
			!registrarHidden &&
			!ways.some((way) => way.grant.rung === 'registrar')
		)
			for (const power of MODIFIER) shown.add(power);
		return {
			key,
			can: new Set(POWERS.filter((p) => says[p] ?? shown.has(p))),
			ways,
			ended: own.filter((g) => g.subject === key && hasEnded(g, now)),
		};
	});
}

/** The grants on the object itself to a role that show on nobody's row. */
export const idleGrants = ({ grants }: AccessFacts, people: readonly Person[]): StoredGrant[] =>
	grants.filter(
		(grant) =>
			grant.at === 0 &&
			roleIdOf(grant.subject) !== null &&
			!people.some((person) => person.ways.some((way) => way.grant === grant)),
	);

/** What someone can do that no grant shown explains. */
export function unexplained(person: Pick<Person, 'can' | 'ways'>, facts: AccessFacts): Power[] {
	const shown = powersOf(person.ways, facts);
	return POWERS.filter((p) => person.can.has(p) && !shown.has(p));
}

export type Without = {
	/** On anything but a table, a grant on something in it may still show it to them. */
	loses: Power[];
	keeps: Power[];
	/** The grants that keep it for them, or `null` when one that is not shown does. */
	through: readonly Way[] | null;
};

/** What someone loses and keeps when one grant is taken back. What no grant shown explains is kept, because the grant
 *  taken back is not what gives it. */
export function without(
	person: Pick<Person, 'can' | 'ways'>,
	grant: StoredGrant,
	facts: AccessFacts,
): Without {
	const left = person.ways.filter((way) => way.grant !== grant);
	const before = powersOf(person.ways, facts);
	const after = powersOf(left, facts);
	const has = POWERS.filter((p) => person.can.has(p));
	const loses = has.filter((p) => before.has(p) && !after.has(p));
	const keeps = has.filter((p) => !loses.includes(p));
	const through: Way[] = [];
	const covered = new Set<Power>();
	for (const way of left) {
		const adds = way.gives.filter((p) => keeps.includes(p) && !covered.has(p));
		if (adds.length > 0) through.push(way);
		for (const power of adds) covered.add(power);
	}
	if (keeps.includes('give') && !covered.has('give'))
		through.push(...left.filter((way) => way.grant.rung === 'pass_grants'));
	return { loses, keeps, through: keeps.every((p) => after.has(p)) ? through : null };
}
