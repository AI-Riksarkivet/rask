/**
 * Who can do what, and why, from the tuple store, which only an estate admin may read. The store tells which grants reach
 * someone. Which of them give the action asked about is the authorization model's to say, so each is put to it.
 */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { query } from '#lib/reads.svelte.ts';
import {
	checkAccess,
	fetchAccessModel,
	fetchObjectTuples,
	fetchStoredRole,
	listObjects,
	listUsers,
	simulate,
} from '#lib/remote/access.api.ts';
import { roleIdOf } from '#lib/remote/people.api.ts';
import { CONTAINED_BY, MANAGED_SWITCH, type Tuple } from '../access.ts';
import type { TupleFact } from './assertion.ts';
import { isContainer, refusalReason, type Place } from './levels.ts';
import { isGrantee, principalKey, storeSubject } from './principal.ts';
import { rolesBehind } from './reach.api.ts';
import { endOf, type ModelConditions } from './time-box.ts';
import { waysOf, type AccessFacts, type StoredGrant, type Way } from './ways.ts';

/** Far more than a name can have, for a store whose objects contain each other. */
const MOST_LEVELS = 20;

/** No identity provider vouches for this key, so whoever is asked about under it holds only the grant put to the model. */
const NOBODY = 'user:nobody~holds-nothing';

type StoredLevel = { object: string; name: string | null; tuples: Tuple[]; truncated: boolean };

/** The tuples on an object and on each object that contains it, nearest first. */
async function readLevels(
	object: string,
	below: readonly string[] = [],
): Promise<ApiResult<StoredLevel[]>> {
	const read = await fetchObjectTuples(object);
	if (!read.ok) return read;
	const { tuples, truncated } = read.data;
	const [first] = tuples;
	// The store answers a table named by its name with its uuid object.
	const here: StoredLevel = {
		object: first?.object ?? object,
		name: first?.name ?? null,
		tuples,
		truncated,
	};
	const container = tuples.find((t) => CONTAINED_BY.has(t.relation) && !isGrantee(t.user))?.user;
	if (container === undefined || below.includes(container) || below.length >= MOST_LEVELS)
		return { ok: true, data: [here] };
	const above = await readLevels(container, [...below, here.object]);
	return above.ok ? { ok: true, data: [here, ...above.data] } : above;
}

/** The place an object of the store names, by its catalog name where the store gave one. */
function placeOf(object: string, name: string | null | undefined): Place {
	const colon = object.indexOf(':');
	return { kind: object.slice(0, colon), id: name ?? object.slice(colon + 1) };
}

/** The same, with a role by its name, which the store does not hold. */
async function namedPlace(object: string, name: string | null | undefined): Promise<Place> {
	const place = placeOf(object, name);
	if (place.kind !== 'role') return place;
	return { kind: 'role', id: (await fetchStoredRole(place.id)).name ?? place.id };
}

/** Who a question is about. */
export type Asker = {
	/** A principal key, or a role's people as `role:<id>#assignee`. */
	key: string;
	/** The role's name, or its id where it has none; `null` for a person. */
	role: string | null;
};

async function askerOf(user: string): Promise<Asker> {
	const key = principalKey(user);
	const role = roleIdOf(key);
	return { key, role: role === null ? null : ((await fetchStoredRole(role)).name ?? role) };
}

const grantsOn = (
	{ tuples }: StoredLevel,
	at: number,
	conditions: ModelConditions,
): StoredGrant[] =>
	tuples
		.filter((t) => isGrantee(t.user) && t.relation !== MANAGED_SWITCH)
		.map((t) => ({
			at,
			subject: principalKey(t.user),
			rung: t.relation,
			since: t.since ?? null,
			expiresAt: endOf(t.condition, conditions),
			declared: false,
		}));

type Stored = {
	facts: AccessFacts;
	levels: readonly StoredLevel[];
};

async function readStored(object: string): Promise<ApiResult<Stored>> {
	const [levels, model] = await Promise.all([readLevels(object), fetchAccessModel()]);
	if (!levels.ok) return levels;
	if (!model.ok) return model;
	const grants = levels.data.flatMap((level, at) => grantsOn(level, at, model.data.conditions));
	const roles = await rolesBehind(
		grants.map((g) => g.subject),
		async (role) => {
			const { name, members } = await fetchStoredRole(role);
			return { name, members: members?.map(principalKey) ?? null };
		},
	);
	return {
		ok: true,
		data: {
			levels: levels.data,
			facts: {
				levels: levels.data.map(({ object: on, name }) => placeOf(on, name)),
				grants,
				roles,
				managed: levels.data.map(({ tuples }) => tuples.some((t) => t.relation === MANAGED_SWITCH)),
			},
		},
	};
}

/** What an answer rests on, among the grants that reach someone. */
export type Basis = {
	/** `alone`: each of `ways` gives it by itself. `together`: none does, and all of them do. `inside`: a grant on
	 *  something in the object does. `unfound`: no grant that was read does. `unknown`: the model did not tell. */
	by: 'alone' | 'together' | 'inside' | 'unfound' | 'unknown';
	ways: readonly Way[];
};

type Asked = { relation: string; object: string };

/** The most grants that one question may add to the store. */
const MOST_ADDED = 10;

/** Whether these grants give what was asked to somebody who holds nothing else; `null` when the model did not tell. Equal
 *  questions are asked once, because a read under way or just made is used again. */
async function enough(
	ways: readonly Way[],
	{ relation, object }: Asked,
	levels: readonly StoredLevel[],
): Promise<boolean | null> {
	const added = new Map(
		ways.map(({ grant: { at, rung } }) => [
			`${at} ${rung}`,
			{ user: NOBODY, relation: rung, object: levels[at]?.object ?? object },
		]),
	);
	if (added.size > MOST_ADDED) return null;
	const answer = await simulate({
		user: NOBODY,
		relation,
		object,
		hypothetical: [...added.values()],
	});
	return answer.ok ? answer.data.allowed : null;
}

/** What the model lets a grant on something in a container give on the container itself. */
const GIVEN_FROM_INSIDE: ReadonlySet<string> = new Set(['can_get_metadata', 'visible_below']);

/** What lets someone do what was asked. */
async function basisOf(
	ways: readonly Way[],
	asked: Asked,
	{ levels, facts }: Stored,
): Promise<Basis> {
	const alone = await Promise.all(ways.map((way) => enough([way], asked, levels)));
	const giving = ways.filter((_, i) => alone[i] === true);
	if (giving.length > 0) return { by: 'alone', ways: giving };
	const together = ways.length > 1 ? await enough(ways, asked, levels) : false;
	if (together === true) return { by: 'together', ways };
	if (together === null || alone.includes(null)) return { by: 'unknown', ways };
	const container = isContainer(facts.levels[0]?.kind ?? '');
	const whole =
		levels.every((level) => !level.truncated) &&
		[...facts.roles.values()].every((role) => role.members !== null);
	return {
		by: container && whole && GIVEN_FROM_INSIDE.has(asked.relation) ? 'inside' : 'unfound',
		ways: [],
	};
}

/** A person's key, or a role's people, as a stored tuple names them. */
const asStored = (key: string): string => (roleIdOf(key) === null ? storeSubject(key) : key);

const bare = ({ user, relation, object }: TupleFact): TupleFact => ({ user, relation, object });

/** The stored tuples that a verdict on one person rests on, which a test of the model needs beside it. */
function proofOf(
	person: string,
	ways: readonly Way[],
	levels: readonly StoredLevel[],
): TupleFact[] {
	const held = ways.flatMap(({ grant, roles }): TupleFact[] => {
		// Each role on the way is held by the one before it, and the last of them holds the grant.
		const holders = [asStored(person), ...roles.map((role) => `role:${role}#assignee`)];
		const memberships = roles.map((role, i) => ({
			user: holders[i] ?? '',
			relation: 'assignee',
			object: `role:${role}`,
		}));
		const on = levels[grant.at]?.object ?? '';
		return [...memberships, { user: holders.at(-1) ?? '', relation: grant.rung, object: on }];
	});
	const structure = levels
		.flatMap((level) => level.tuples)
		.filter((t) => CONTAINED_BY.has(t.relation) || t.relation === MANAGED_SWITCH)
		.map(bare);
	return [
		...new Map(
			[...held, ...structure].map((t) => [`${t.user} ${t.relation} ${t.object}`, t]),
		).values(),
	];
}

type Answered = Asked & {
	place: Place;
	/** Why the grants behind the answer could not be read, or `null`. */
	unread: string | null;
	/** An object holds more tuples than were read, so a grant may be missing. */
	partial: boolean;
	facts: AccessFacts | null;
};

export type Why = Answered & {
	who: Asker;
	allowed: boolean;
	/** Where the answer is no, `ways` holds every grant that reaches them. */
	basis: Basis;
	/** The tuples from which the model comes to the answer; `null` when those that were read do not lead to it. */
	proof: readonly TupleFact[] | null;
};

/** Whether someone may do something, and every grant of theirs that reaches the object. */
export const fetchWhy = query(
	v.object({ user: v.string(), relation: v.string(), object: v.string() }),
	async (asked): Promise<ApiResult<Why>> => {
		const [verdict, stored] = await Promise.all([checkAccess(asked), readStored(asked.object)]);
		if (!verdict.ok) return verdict;
		const { user, relation, object, name } = verdict.data.checked;
		const answer = {
			who: await askerOf(user),
			allowed: verdict.data.allowed,
			relation,
			object,
			place: await namedPlace(object, name),
		};
		if (!stored.ok)
			return {
				ok: true,
				data: {
					...answer,
					unread: refusalReason(stored.status, stored.detail),
					partial: false,
					facts: null,
					basis: { by: 'unknown', ways: [] },
					proof: null,
				},
			};
		const { facts, levels } = stored.data;
		const ways = waysOf(answer.who.key, facts, Date.now());
		const basis: Basis = answer.allowed
			? await basisOf(ways, answer, stored.data)
			: { by: 'unfound', ways };
		const told = !answer.allowed || basis.by === 'alone' || basis.by === 'together';
		return {
			ok: true,
			data: {
				...answer,
				unread: null,
				partial: levels.some((level) => level.truncated),
				facts,
				basis,
				proof: told ? proofOf(answer.who.key, ways, levels) : null,
			},
		};
	},
);

export type Who = Answered & {
	people: readonly { key: string; basis: Basis }[];
	/** Everyone who signs in holds it. */
	everyone: boolean;
	/** The store may have left people out. */
	truncated: boolean;
	/** Whoever has access to something in the object sees the object too, and is not among `people`. */
	seenFromInside: boolean;
};

/** Everyone who may do something on an object, through a role or a grant above it too, and what lets them. */
export const fetchWho = query(
	v.object({ relation: v.string(), object: v.string() }),
	async (asked): Promise<ApiResult<Who>> => {
		const [listed, stored] = await Promise.all([listUsers(asked), readStored(asked.object)]);
		if (!listed.ok) return listed;
		const { users, relation, object, name, truncated, also_held_beneath } = listed.data;
		const keys = users.map(principalKey);
		const answer = {
			relation,
			object,
			place: await namedPlace(object, name),
			everyone: keys.includes('*'),
			truncated,
			seenFromInside: also_held_beneath,
		};
		const people = keys.filter((key) => key !== '*');
		if (!stored.ok)
			return {
				ok: true,
				data: {
					...answer,
					unread: refusalReason(stored.status, stored.detail),
					partial: false,
					facts: null,
					people: people.map((key) => ({ key, basis: { by: 'unknown', ways: [] } })),
				},
			};
		const { facts, levels } = stored.data;
		const now = Date.now();
		return {
			ok: true,
			data: {
				...answer,
				unread: null,
				partial: levels.some((level) => level.truncated),
				facts,
				people: await Promise.all(
					people.map(async (key) => ({
						key,
						basis: await basisOf(waysOf(key, facts, now), answer, stored.data),
					})),
				),
			},
		};
	},
);

export type What = {
	who: Asker;
	found: readonly { object: string; place: Place }[];
	/** The store may have left objects out. */
	truncated: boolean;
};

/** Every object of a type on which someone may do something, through a grant above it too. */
export const fetchWhat = query(
	v.object({ user: v.string(), relation: v.string(), type: v.string() }),
	async (asked): Promise<ApiResult<What>> => {
		const listed = await listObjects(asked);
		if (!listed.ok) return listed;
		const { user, objects, names, truncated } = listed.data;
		return {
			ok: true,
			data: {
				who: await askerOf(user),
				found: await Promise.all(
					objects.map(async (object) => ({
						object,
						place: await namedPlace(object, names[object]),
					})),
				),
				truncated,
			},
		};
	},
);
