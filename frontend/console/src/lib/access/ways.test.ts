import { describe, expect, it } from 'vitest';
import { facts, grant, NOW } from './test-facts.ts';
import {
	peopleOf,
	POWERS,
	powersOf,
	unexplained,
	waysOf,
	without,
	type AccessFacts,
	type Power,
} from './ways.ts';

const can = (person: string, all: AccessFacts): Power[] => {
	const powers = powersOf(waysOf(person, all, NOW), all);
	return POWERS.filter((p) => powers.has(p));
};

describe('waysOf', () => {
	it('follows a grant to a role through the roles in it to the person', () => {
		const all = facts([grant(2, 'role:analysts#assignee', 'reader')], {
			roles: { analysts: ['dex~ann', 'role:juniors#assignee'], juniors: ['dex~bob'] },
		});
		expect(waysOf('dex~bob', all, NOW).map((way) => way.roles)).toEqual([['juniors', 'analysts']]);
	});

	it('leaves out a grant from the moment it ends', () => {
		const all = facts([
			grant(0, 'dex~bob', 'reader', { expiresAt: new Date(NOW).toISOString() }),
			grant(0, 'dex~bob', 'describer', { expiresAt: new Date(NOW + 1).toISOString() }),
		]);
		expect(waysOf('dex~bob', all, NOW).map((way) => way.grant.rung)).toEqual(['describer']);
	});

	it('puts the grant that gives most first, and of equals the one held highest up', () => {
		const all = facts([
			grant(0, 'dex~bob', 'reader'),
			grant(2, 'dex~bob', 'reader'),
			grant(1, 'dex~bob', 'writer'),
		]);
		expect(waysOf('dex~bob', all, NOW).map((way) => way.grant.at)).toEqual([1, 2, 0]);
	});
});

describe('powersOf', () => {
	it.each([
		['an owner gives access under a switch of its own level', 1, 1, true],
		['an owner gives none under a switch above it', 1, 2, false],
		['the owner of a warehouse gives none under its own switch', 2, 2, false],
	])('%s', (_, at, managed, expected) => {
		const all = facts([grant(at, 'dex~bob', 'owner')], { managed: [managed] });
		expect(can('dex~bob', all).includes('give')).toBe(expected);
	});

	it.each([
		['gives access together with another level', ['reader'], true],
		['gives none alone', [], false],
		['gives none with a right that is not passed on', ['decider'], false],
	])('pass_grants %s', (_, others, expected) => {
		const all = facts(['pass_grants', ...others].map((rung) => grant(0, 'dex~bob', rung)));
		expect(can('dex~bob', all).includes('give')).toBe(expected);
	});

	it.each<[string, AccessFacts, Power[]]>([
		['a creator above a table', facts([grant(1, 'dex~bob', 'creator')]), []],
		[
			'a creator on a namespace',
			facts([grant(0, 'dex~bob', 'creator')], { on: 'namespace' }),
			['see', 'create'],
		],
		[
			'a member of the project of a warehouse',
			facts([grant(1, 'dex~bob', 'member')], { on: 'warehouse' }),
			[],
		],
		[
			'a role creator on a project',
			facts([grant(0, 'dex~bob', 'role_creator')], { on: 'project' }),
			['see', 'make_roles'],
		],
		[
			'a role creator on the project of a warehouse',
			facts([grant(1, 'dex~bob', 'role_creator')], { on: 'warehouse' }),
			[],
		],
		['a tagger', facts([grant(0, 'dex~bob', 'tagger')]), ['tag']],
	])('%s', (_, all, expected) => {
		expect(can('dex~bob', all)).toEqual(expected);
	});
});

describe('peopleOf', () => {
	/** What the catalog lists; `cut` names the actions whose list it cut short. */
	const holders = (actions: Record<string, string[]>, cut: string[] = []) =>
		new Map(
			Object.entries(actions).map(([action, users]) => [
				action,
				{ people: new Set(users), cut: cut.includes(action) },
			]),
		);
	const abilities = (people: ReturnType<typeof peopleOf>) =>
		Object.fromEntries(people.map((p) => [p.key, POWERS.filter((power) => p.can.has(power))]));

	it('takes what each person can do from the catalog, and adds who holds a grant that gives nothing', () => {
		const listed = holders({
			can_get_metadata: ['dex~ann', 'dex~bob'],
			can_read_data: ['dex~ann'],
			can_write_data: [],
			can_drop: [],
			can_maintain: [],
			can_grant_reader: ['dex~ann'],
		});
		const all = facts([grant(0, 'dex~bob', 'reader'), grant(0, 'dex~cat', 'pass_grants')]);
		expect(abilities(peopleOf('table', listed, all, NOW))).toEqual({
			'dex~ann': ['see', 'read', 'give'],
			'dex~bob': ['see'],
			'dex~cat': [],
		});
	});

	it('does not deny what a list cut short leaves open', () => {
		const listed = holders({ can_get_metadata: ['dex~ann'], can_read_data: ['dex~ann'] }, [
			'can_read_data',
		]);
		const all = facts([grant(0, 'dex~bob', 'reader')]);
		expect(abilities(peopleOf('table', listed, all, NOW))['dex~bob']).toEqual(['read']);
	});

	it('names no grant for what the catalog denies, as when managed access above could not be read', () => {
		const listed = holders({ can_get_metadata: ['dex~ann'], can_grant_reader: [] });
		const [ann] = peopleOf('table', listed, facts([grant(1, 'dex~ann', 'owner')]), NOW);
		expect(ann?.ways[0]?.gives).not.toContain('give');
	});

	it('adds who maintains a container through a role above it, which no action of the container tells', () => {
		const all = facts([grant(1, 'role:care#assignee', 'maintainer')], {
			on: 'namespace',
			roles: { care: ['dex~dan'] },
		});
		expect(abilities(peopleOf('namespace', holders({ can_delete: [] }), all, NOW))).toEqual({
			'dex~dan': ['maintain'],
		});
	});

	it('tells a modifier of a warehouse from a registrar, who registers tables too', () => {
		const listed = holders({
			can_get_metadata: ['dex~ann', 'dex~bob'],
			can_register_table: ['dex~ann', 'dex~bob'],
			can_create_table: ['dex~ann'],
		});
		const registrar = grant(0, 'dex~bob', 'registrar');
		const all = facts([registrar], { on: 'warehouse' });
		expect(abilities(peopleOf('warehouse', listed, all, NOW))).toEqual({
			'dex~ann': ['see', 'read', 'write', 'manage', 'maintain', 'create', 'register', 'tag'],
			'dex~bob': ['see', 'register'],
		});
		// She may be in a role that registers, whose people the reader may not see.
		const hidden = facts([registrar, grant(0, 'role:intake#assignee', 'registrar')], {
			on: 'warehouse',
			roles: { intake: null },
		});
		expect(abilities(peopleOf('warehouse', listed, hidden, NOW))['dex~ann']).toEqual([
			'see',
			'create',
			'register',
		]);
	});
});

describe('without', () => {
	const own = grant(0, 'dex~bob', 'modifier');
	const all = facts([own, grant(2, 'dex~bob', 'reader')]);
	const bob = (...more: Power[]) => {
		const ways = waysOf('dex~bob', all, NOW);
		return { ways, can: new Set([...powersOf(ways, all), ...more]) };
	};

	it('loses only what no other grant gives, and names the grants that keep the rest', () => {
		const { loses, keeps, through } = without(bob(), own, all);
		expect(loses).toEqual(['write', 'manage', 'maintain', 'tag']);
		expect(keeps).toEqual(['see', 'read']);
		expect(through?.map((way) => way.grant.at)).toEqual([2]);
	});

	it('keeps what no grant shown explains, and then names none for it', () => {
		expect(unexplained(bob('give'), all)).toEqual(['give']);
		const { keeps, through } = without(bob('give'), own, all);
		expect(keeps).toEqual(['see', 'read', 'give']);
		expect(through).toBeNull();
	});
});
