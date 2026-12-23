import { describe, expect, it } from 'vitest';
import { facts, grant, NOW } from './test-facts.ts';
import { formatZoned } from '@ui-kit/core/utils';
import {
	alsoWords,
	doInWords,
	giveWords,
	idleWords,
	managedWords,
	refusedWords,
	takeBackWords,
} from './way-words.ts';
import {
	ABILITIES,
	powersOf,
	waysOf,
	type AccessFacts,
	type Person,
	type Power,
	type StoredGrant,
} from './ways.ts';

/** Someone as the list of people shows them, who can do what their grants give. */
function shown(key: string, all: AccessFacts): Person {
	const ways = waysOf(key, all, NOW);
	return { key, ways, can: powersOf(ways, all), ended: [] };
}

describe('doInWords', () => {
	it.each<[string, readonly Power[], string]>([
		['some abilities', ['see', 'read', 'give'], 'see, read or give access to it'],
		['all of them', ABILITIES, 'do anything on it'],
		[
			'a right beside them',
			['see', 'tag', 'classify'],
			'see it, move version tags, or classify columns',
		],
		['a right alone', ['tag'], 'move version tags'],
		['a right that another one implies', ['make_roles', 'manage_roles'], 'manage roles'],
	])('says what someone can no longer do: %s', (_, powers, expected) => {
		expect(doInWords(powers, 'it', 'or')).toBe(expected);
	});
});

describe('takeBackWords', () => {
	/** What the question says when the first of the grants is taken back. */
	function asked(all: AccessFacts, more: readonly Power[] = [], partial = false): string {
		const [first] = all.grants as [StoredGrant];
		const { ways, can } = shown(first.subject, all);
		return takeBackWords(first, { ways, can: new Set([...can, ...more]) }, all, NOW, partial);
	}
	const ann = (at: number, rung: string, more?: Partial<StoredGrant>) =>
		grant(at, 'dex~ann', rung, more);

	it.each<[string, string, string]>([
		[
			'says that nothing else is left on a table',
			asked(facts([ann(0, 'writer')])),
			'They can no longer see, read or write this table. Nothing else gives them access.',
		],
		[
			'says what is kept, and through what',
			asked(facts([ann(0, 'writer'), ann(2, 'reader')])),
			'They can no longer write this table. They can still see and read it, as reader of warehouse wh.',
		],
		[
			'says that a right is kept',
			asked(facts([ann(0, 'owner'), ann(0, 'tagger')])),
			'They can no longer see, read, write, manage, maintain or give access to this table, or classify columns. ' +
				'They can still move version tags, as tagger of this table.',
		],
		[
			'names the grant that keeps passing levels on',
			asked(facts([ann(0, 'writer'), ann(2, 'reader'), ann(0, 'pass_grants')])),
			'They can no longer write this table. ' +
				'They can still see, read and give access to it, as reader of warehouse wh, and as access delegate of this table.',
		],
		[
			'names the object when only a right ends',
			asked(facts([ann(0, 'creator'), ann(0, 'reader')], { on: 'namespace' })),
			'They can no longer make namespaces and tables in this namespace. ' +
				'They can still see and read it, as reader of this namespace.',
		],
		[
			'names no grant for what none of those shown explains',
			asked(facts([ann(0, 'writer')]), ['maintain']),
			'They can no longer see, read or write this table. They can still maintain it.',
		],
		[
			'says when nothing is lost, whatever the reader may not see',
			asked(facts([ann(0, 'reader'), ann(1, 'reader')]), [], true),
			'They lose nothing they can do now. They can still see and read it, as reader of namespace ns.',
		],
		[
			'does not say that sight of a container ends',
			asked(facts([ann(0, 'reader')], { on: 'namespace' })),
			'They can no longer see or read this namespace. ' +
				'What they hold on something in it stays, and may still show it to them.',
		],
		[
			'leaves open what is held inside when sight is not at stake',
			asked(facts([ann(0, 'decider')], { on: 'warehouse' })),
			'They can no longer ask what others may do. What they hold on something in it stays.',
		],
		[
			'leaves open what the reader may not see',
			asked(facts([ann(0, 'reader')]), [], true),
			'They can no longer see or read this table. A grant that is not visible to you may keep some of it for them.',
		],
		[
			'says that a grant that has ended gives nothing',
			asked(facts([ann(0, 'reader', { expiresAt: new Date(NOW).toISOString() })])),
			'It has ended, so nothing changes.',
		],
		[
			'tells what everyone in a role loses, the right that no column shows included',
			asked(facts([grant(0, 'role:care#assignee', 'maintainer')], { roles: { care: null } })),
			'Everyone in the role loses the right to maintain this table. What another grant gives any of them stays.',
		],
		[
			'says when nobody is in the role',
			asked(facts([grant(0, 'role:care#assignee', 'reader')], { roles: { care: [] } })),
			'Nobody is in the role, so nobody loses anything.',
		],
	])('%s', (_, said, expected) => {
		expect(said).toBe(expected);
	});
});

describe('giveWords', () => {
	/** What the dialog says of a level for Ann, who holds others on the table or its warehouse. */
	const toAnn = (level: string, ...holds: StoredGrant[]): string => {
		const all = facts(holds);
		return giveWords([level], 'Ann', shown('dex~ann', all), all);
	};
	const reads = grant(2, 'dex~ann', 'reader');

	it.each([
		['someone who holds nothing', toAnn('reader'), 'Ann will be able to see and read this table.'],
		[
			'what it adds, and through what the rest is held',
			toAnn('writer', reads),
			'Ann can already see and read it, as reader of warehouse wh. With this they can also write it.',
		],
		[
			'what it adds, when no one grant gives the rest',
			toAnn('modifier', reads, grant(0, 'dex~ann', 'tagger')),
			'Ann can already see and read it, and move version tags. With this they can also write, manage and maintain it.',
		],
		[
			'a level that adds nothing',
			toAnn('describer', reads),
			'Ann can already do all of this, as reader of warehouse wh.',
		],
		[
			'the right to pass levels on, together with a level',
			toAnn('pass_grants', reads),
			'Ann will be able to give access to this table.',
		],
		[
			'the right to pass levels on, without one',
			toAnn('pass_grants'),
			'This lets Ann do nothing until they hold another level here too.',
		],
		[
			'the right to pass levels on, for someone who gives access already',
			toAnn('pass_grants', grant(0, 'dex~ann', 'owner')),
			'This adds nothing to what Ann can do.',
		],
		[
			'everyone in a role',
			giveWords(['writer'], 'the role care', 'role', facts([])),
			'Everyone in the role care will be able to see, read and write this table.',
		],
		[
			'everyone in a role, by a level that gives nothing by itself',
			giveWords(['pass_grants'], 'the role care', 'role', facts([])),
			'Everyone in the role care will be able to give others the levels they hold.',
		],
	])('says what a grant changes: %s', (_, said, expected) => {
		expect(said).toBe(expected);
	});
});

describe('refusedWords', () => {
	const care = (members: string[] | null): AccessFacts => facts([], { roles: { care: members } });

	it.each([
		['oneself', 'dex~ann', care(null), 'nobody may raise their own access'],
		['someone else', 'dex~bob', care(null), 'you may no longer give this level on this table'],
		[
			'a role the reader is in',
			'role:care#assignee',
			care(['dex~ann']),
			'you are in the role, and nobody may raise their own access',
		],
		[
			'a role the reader is not in',
			'role:care#assignee',
			care(['dex~bob']),
			'you may no longer give this level on this table',
		],
		[
			'a role whose people the reader may not see',
			'role:care#assignee',
			care(null),
			'you may no longer give this level on this table, or you are in the role, and nobody may raise their own access',
		],
	])('says why a grant was refused: to %s', (_, subject, all, expected) => {
		expect(refusedWords(subject, 'dex~ann', all)).toBe(expected);
	});
});

describe('alsoWords', () => {
	const said = (...rungs: string[]): string[] => {
		const all = facts(
			rungs.map((rung) => grant(0, 'dex~ann', rung)),
			{ on: 'namespace' },
		);
		return alsoWords(shown('dex~ann', all));
	};

	it.each([
		[
			'the rights that no column shows',
			['tagger', 'classifier'],
			['moves version tags', 'classifies columns'],
		],
		['nothing for an owner, who has them all', ['owner', 'tagger'], []],
		['nothing for a creator, whom the column for writing tells', ['creator'], []],
		[
			'who gives others only what they hold',
			['pass_grants', 'reader'],
			['gives others only what they hold'],
		],
	])('says %s', (_, rungs, expected) => {
		expect(said(...rungs)).toEqual(expected);
	});
});

describe('idleWords', () => {
	const care = (rung: string, members: string[] | null, more?: Partial<StoredGrant>): string => {
		const held = grant(0, 'role:care#assignee', rung, more);
		return idleWords(held, facts([held], { roles: { care: members } }), NOW);
	};

	it.each([
		[
			'nobody is in it',
			care('reader', []),
			'The role care is a reader of this table, and nobody is in it.',
		],
		[
			'the reader may not see who is in it',
			care('reader', null),
			'The role care is a reader of this table. Who is in it is not visible to you.',
		],
		[
			'the level gives nothing by itself',
			care('pass_grants', ['dex~ann']),
			'The role care is an access delegate of this table, which by itself gives nobody in it anything.',
		],
		[
			'its grant has ended',
			care('reader', ['dex~ann'], { expiresAt: new Date(NOW).toISOString() }),
			`The role care was a reader of this table. That grant ended ${formatZoned(NOW)}.`,
		],
	])('says why a role shows on no row: %s', (_, said, expected) => {
		expect(said).toBe(expected);
	});
});

describe('managedWords', () => {
	it.each([
		[
			'an owner under a switch above, whatever the object’s own says',
			facts([], { on: 'namespace', managed: [0, 1] }),
			'Managed access is on for warehouse wh: owning this namespace does not let anybody give access to it.',
		],
		[
			'the owners of what is in a namespace with a switch of its own, and not its own owner',
			facts([], { on: 'namespace', managed: [0] }),
			'Managed access is on here: owning something in this namespace does not let anybody give access to it.',
		],
		[
			'the owner of a warehouse with a switch of its own',
			facts([], { on: 'warehouse', managed: [0] }),
			'Managed access is on here: owning this warehouse, or something in it, does not let anybody give access.',
		],
		['nobody without a switch', facts([]), null],
	])('takes the right to give access from %s', (_, all, expected) => {
		expect(managedWords(all)).toBe(expected);
	});
});
