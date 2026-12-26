/** How the ways in `ways.ts` read: in a table cell, in a sentence, and as the steps of a path. */
import { leafSegment } from '#lib/api/identifiers.ts';
import { pathInWarehouse } from '#lib/catalog-trail.ts';
import { roleIdOf } from '#lib/remote/people.api.ts';
import { endsInWords, isContainer, levelName, type Place } from './levels.ts';
import { machineOf } from './principal-names.ts';
import { aRung, rungNoun } from './rungs.ts';
import {
	ABILITIES,
	givenBy,
	hasEnded,
	peopleIn,
	RIGHTS,
	rolesTo,
	without,
	type Ability,
	type AccessFacts,
	type Person,
	type Power,
	type Right,
	type StoredGrant,
	type Way,
} from './ways.ts';

const VERBS: Readonly<Record<Ability, string>> = {
	see: 'see',
	read: 'read',
	write: 'write',
	manage: 'manage',
	maintain: 'maintain',
	give: 'give access',
};

type RightWords = {
	/** After `can`, where the object is called `it`. */
	can: (it: string) => string;
	/** Under the name of who has it. */
	does: string;
	/** What says it already, where that stands beside it. */
	saidBy: Power | null;
};
const RIGHT_WORDS: Readonly<Record<Right, RightWords>> = {
	create: {
		can: (it) => `make namespaces and tables in ${it}`,
		does: 'makes namespaces and tables',
		saidBy: 'write',
	},
	register: {
		can: () => 'register files as tables',
		does: 'registers files as tables',
		saidBy: 'manage',
	},
	tag: { can: () => 'move version tags', does: 'moves version tags', saidBy: 'manage' },
	classify: { can: () => 'classify columns', does: 'classifies columns', saidBy: null },
	decide: {
		can: () => 'ask what others may do',
		does: 'asks what others may do',
		saidBy: 'manage_roles',
	},
	make_roles: { can: () => 'make roles', does: 'makes roles', saidBy: 'manage_roles' },
	manage_roles: { can: () => 'manage roles', does: 'manages roles', saidBy: null },
};

/** The rights among some powers that nothing beside them says already. */
const rightsToSay = (powers: readonly Power[]): Right[] =>
	RIGHTS.filter((right) => {
		const { saidBy } = RIGHT_WORDS[right];
		return powers.includes(right) && (saidBy === null || !powers.includes(saidBy));
	});

const inARow = (words: readonly string[], joined: 'and' | 'or'): string =>
	words.length < 2
		? (words[0] ?? 'do nothing')
		: `${words.slice(0, -1).join(', ')} ${joined} ${words.at(-1)}`;

/** `see and read this table`, `give access to this table, and classify columns`, or `do everything on this table`. With
 *  `or`, after `no longer`: `see or read this table`, `do anything on this table`. */
export function doInWords(
	powers: readonly Power[],
	object: string,
	joined: 'and' | 'or' = 'and',
	/** Whether all the abilities together read `everything` or `anything`. */
	summed = true,
): string {
	const abilities = ABILITIES.filter((a) => powers.includes(a));
	if (summed && abilities.length === ABILITIES.length)
		return `do ${joined === 'and' ? 'everything' : 'anything'} on ${object}`;
	const it = abilities.length === 0 ? object : 'it';
	const rights = rightsToSay(powers).map((right) => RIGHT_WORDS[right].can(it));
	if (abilities.length === 0) return inARow(rights, joined);
	const words = inARow(
		abilities.map((a) => VERBS[a]),
		joined,
	);
	const onObject = `${words} ${abilities.at(-1) === 'give' ? 'to ' : ''}${object}`;
	const last = rights.at(-1);
	return last === undefined
		? onObject
		: `${[onObject, ...rights.slice(0, -1)].join(', ')}, ${joined} ${last}`;
}

const inCatalog = (kind: string): boolean => kind === 'namespace' || kind === 'table';

/** The object's own name, without what contains it. */
export const ownName = ({ kind, id }: Place): string => (inCatalog(kind) ? leafSegment(id) : id);

const inWords = ({ kind, id }: Place): string =>
	`${kind} ${inCatalog(kind) ? pathInWarehouse(id) : id}`;

/** A role whose name the reader may not read, by the start of its id. */
export const roleIdInShort = (role: string): string => role.slice(0, 8);

/** A role by its name, or by the start of its id when the reader may not read the name. */
export const roleWords = (role: string, roles: AccessFacts['roles']): string =>
	roles.get(role)?.name ?? roleIdInShort(role);

type Facts = Pick<AccessFacts, 'levels' | 'roles'>;

const heldOn = ({ grant }: Way, { levels }: Facts, name: (level: Place) => string): string => {
	const level = levels[grant.at];
	if (level === undefined) return '';
	return ` of ${grant.at === 0 ? `this ${level.kind}` : name(level)}`;
};
const byKind = (level: Place): string => `${level.kind} ${ownName(level)}`;

/** `writer of warehouse acme`, `role admins, admin of project acme`. */
export function throughWords(way: Way, facts: Facts): string {
	const [role] = way.roles;
	const by = role === undefined ? '' : `role ${roleWords(role, facts.roles)}, `;
	return `${by}${rungNoun(way.grant.rung)}${heldOn(way, facts, byKind)}`;
}

/** The same after what someone can do: `as writer of warehouse acme`, `through the role admins, an admin of project
 *  acme`. */
function byWords(way: Way, facts: Facts): string {
	const [role] = way.roles;
	const where = heldOn(way, facts, byKind);
	return role === undefined
		? `as ${rungNoun(way.grant.rung)}${where}`
		: `through the role ${roleWords(role, facts.roles)}, ${aRung(way.grant.rung)}${where}`;
}

/** What the way makes of the person: `an owner of warehouse acme`, `in the role admins, which is an admin of project
 *  acme`. */
export function holdsWords(way: Way, facts: Facts): string {
	const holds = `${aRung(way.grant.rung)}${heldOn(way, facts, inWords)}`;
	const path = way.roles.map((role) => `the role ${roleWords(role, facts.roles)}`);
	return path.length === 0 ? holds : `in ${path.join(', which is in ')}, which is ${holds}`;
}

/** Why someone can do what `does` says, or, without it, only what they hold. */
export function reasonWords(
	person: { key: string; name: string },
	does: string | null,
	way: Way,
	facts: Facts,
): string {
	const holds = holdsWords(way, facts);
	const inherits = way.grant.at === 0 ? '' : ', and everything in it inherits that';
	const they = machineOf(person.key) === null ? 'they are' : 'it is';
	return does === null
		? `${person.name} is ${holds}${inherits}.`
		: `${person.name} can ${does} because ${they} ${holds}${inherits}.`;
}

/** What someone can do that no column says, for the line under their name. */
export function alsoWords({ can, ways }: Pick<Person, 'can' | 'ways'>): string[] {
	// An owner and an admin have every right that goes with their level, and their row is full without it.
	const withLevel = new Set(
		ways
			.filter(({ grant }) => grant.rung === 'owner' || grant.rung === 'admin')
			.flatMap((way) => way.gives),
	);
	const onlyOwn = can.has('give') && ways.length > 0 && !ways.some((w) => w.gives.includes('give'));
	return [
		...rightsToSay([...can])
			// The column for writing says who makes new tables.
			.filter((right) => right !== 'create' && !withLevel.has(right))
			.map((right) => RIGHT_WORDS[right].does),
		...(onlyOwn && ways.some(({ grant }) => grant.rung === 'pass_grants')
			? ['gives others only what they hold']
			: []),
	];
}

/** What managed access takes away on the container that switches it on. */
export const switchedOnWords = (kind: string): string =>
	kind === 'warehouse'
		? 'Managed access is on here: owning this warehouse, or something in it, does not let anybody give access.'
		: `Managed access is on here: owning something in this ${kind} does not let anybody give access to it.`;

/** What managed access takes from the owners of the object, or of what is in it; `null` where it takes nothing. */
export function managedWords({ levels, managed }: AccessFacts): string | null {
	const above = managed.indexOf(true, 1);
	const [object, by] = [levels[0], levels[above]];
	if (object === undefined) return null;
	if (by !== undefined)
		return `Managed access is on for ${inWords(by)}: owning this ${object.kind} does not let anybody give access to it.`;
	return managed[0] === true ? switchedOnWords(object.kind) : null;
}

/** Who sees a container and is not in the list of those who can. */
export const insideWords = (kind: string): string =>
	`Whoever has access to something in this ${kind} sees the ${kind} too, and is not in this list.`;

/** The right that levels give everyone in a role, after `the right to` or `will be able to`. */
function givenInWords(rungs: readonly string[], facts: AccessFacts, object: string): string {
	const given = givenBy(rungs, facts);
	return given.length === 0 ? 'give others the levels they hold' : doInWords(given, object);
}

/** What a grant of these levels on the object will change for the person called `name`, whom the list of people may not
 *  hold yet, or for everyone in a role. */
export function giveWords(
	rungs: readonly string[],
	name: string,
	to: 'role' | Person | undefined,
	facts: AccessFacts,
): string {
	const object = `this ${facts.levels[0]?.kind ?? 'object'}`;
	if (to === 'role')
		return `Everyone in ${name} will be able to ${givenInWords(rungs, facts, object)}.`;
	/** The grant that gives them all of these, if one does. */
	const by = (powers: readonly Power[]): string => {
		const way = to?.ways.find(({ gives }) => powers.every((power) => gives.includes(power)));
		return way === undefined ? '' : `, ${byWords(way, facts)}`;
	};
	const level = givenBy(rungs, facts);
	const adds = givenBy(rungs, facts, to?.ways).filter((p) => !to?.can.has(p));
	const has = level.filter((p) => to?.can.has(p));
	if (adds.length > 0)
		return has.length === 0
			? `${name} will be able to ${doInWords(adds, object)}.`
			: `${name} can already ${doInWords(has, 'it')}${by(has)}. With this they can also ${doInWords(adds, 'it')}.`;
	if (level.length > 0) return `${name} can already do all of this${by(level)}.`;
	// `pass_grants` gives nothing by itself.
	const givesBesides = givenBy([...rungs, 'describer'], facts).includes('give');
	return givesBesides && !to?.can.size
		? `This lets ${name} do nothing until they hold another level here too.`
		: `This adds nothing to what ${name} can do.`;
}

/** Why the catalog refuses a level it let the reader offer. It answers the same to a reader who may no longer give it and
 *  to one who would raise their own access. */
export function refusedWords(subject: string, me: string, facts: AccessFacts): string {
	const lost = `you may no longer give this level on this ${facts.levels[0]?.kind ?? 'object'}`;
	const own = 'nobody may raise their own access';
	const role = roleIdOf(subject);
	if (role === null) return subject === me ? own : lost;
	if (rolesTo(me, role, facts.roles) !== null) return `you are in the role, and ${own}`;
	return peopleIn(role, facts.roles).whole ? lost : `${lost}, or you are in the role, and ${own}`;
}

/** What taking a grant back changes: what stops, then what stays and through what. */
export function takeBackWords(
	grant: StoredGrant,
	/** Who holds it, as the list of people shows them. A role's grant is about everyone in the role. */
	holder: Pick<Person, 'can' | 'ways'> | undefined,
	facts: AccessFacts,
	now: number,
	/** Whether a grant that the reader may not see could keep something for them. */
	partial: boolean,
): string {
	const kind = facts.levels[0]?.kind ?? 'object';
	const object = `this ${kind}`;
	if (hasEnded(grant, now)) return 'It has ended, so nothing changes.';
	const role = roleIdOf(grant.subject);
	if (role !== null) {
		const { people, whole } = peopleIn(role, facts.roles);
		if (whole && people.size === 0) return 'Nobody is in the role, so nobody loses anything.';
		return `Everyone in the role loses the right to ${givenInWords([grant.rung], facts, object)}. What another grant gives any of them stays.`;
	}
	if (holder === undefined) return 'What another grant gives them stays.';
	const { loses, keeps, through } = without(holder, grant, facts);
	const says = [
		loses.length === 0
			? 'They lose nothing they can do now.'
			: `They can no longer ${doInWords(loses, object, 'or', keeps.length === 0)}.`,
	];
	if (keeps.length > 0) {
		const by = (through ?? []).map((way) => byWords(way, facts)).join(', and ');
		says.push(`They can still ${doInWords(keeps, 'it')}${by === '' ? '' : `, ${by}`}.`);
	}
	if (loses.length === 0) return says.join(' ');
	if (partial) says.push('A grant that is not visible to you may keep some of it for them.');
	if (isContainer(kind) && loses.includes('see'))
		says.push('What they hold on something in it stays, and may still show it to them.');
	else if (keeps.length === 0 && isContainer(kind))
		says.push('What they hold on something in it stays.');
	else if (keeps.length === 0 && !partial) says.push('Nothing else gives them access.');
	return says.join(' ');
}

/** A grant on the object to a role that shows on nobody's row, and why it does not. */
export function idleWords(grant: StoredGrant, facts: AccessFacts, now: number): string {
	const role = roleIdOf(grant.subject) ?? grant.subject;
	const name = `The role ${roleWords(role, facts.roles)}`;
	const held = `${aRung(grant.rung)} of this ${facts.levels[0]?.kind ?? 'object'}`;
	if (hasEnded(grant, now))
		return `${name} was ${held}. That grant ${endsInWords(grant.expiresAt, now)}.`;
	const { people, whole } = peopleIn(role, facts.roles);
	if (people.size > 0) return `${name} is ${held}, which by itself gives nobody in it anything.`;
	return whole
		? `${name} is ${held}, and nobody is in it.`
		: `${name} is ${held}. Who is in it is not visible to you.`;
}

/** One object on the path from a person to what they can act on. */
export type Step = {
	/** `person`, `account`, or a type of the authorization model. */
	kind: string;
	name: string;
	/** The whole name, when `name` is only its end. */
	title: string | null;
	/** What joins it to the step before. */
	by: string | null;
};

/** What a drawing calls the kind of someone who holds a grant. */
export function kindOfHolder(key: string): string {
	if (roleIdOf(key) !== null) return 'role';
	return machineOf(key) === null ? 'person' : 'account';
}

export function pathOf(person: { key: string; name: string }, way: Way, facts: Facts): Step[] {
	const { grant, roles } = way;
	const containers = facts.levels.slice(0, grant.at + 1).toReversed();
	return [
		{ kind: kindOfHolder(person.key), name: person.name, title: person.key, by: null },
		...roles.map((role): Step => ({
			kind: 'role',
			name: roleWords(role, facts.roles),
			title: role,
			by: 'is in',
		})),
		...containers.map((level, i): Step => ({
			kind: level.kind,
			name: ownName(level),
			title: levelName(level),
			by: i === 0 ? rungNoun(grant.rung) : 'holds',
		})),
	];
}
