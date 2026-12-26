import { afterEach, describe, expect, test, vi } from 'vitest';
import type { ControlEvent } from '#lib/admin/control.ts';
import type { Commit } from '#lib/api/commit-feed.ts';
import { changeOf, changeOfFeed } from './change.ts';
import { countIn, readSpan, spanInWords, spansFrom, writeSpan } from './hours.ts';
import { linesOf, settled } from './list.ts';
import { sentenceOf, textOf, type Names } from './words.ts';

const names: Names = {
	person: (key) => ({ text: key, title: null }),
	role: (id) => id,
	scopeOf: () => 'acme',
};

const NOON = new Date(2023, 4, 10, 12).getTime();
const MINUTE = 60_000;

let made = 0;
const event = (
	action: string,
	object_id: string,
	{ minute = 0, ...rest }: Partial<ControlEvent> & { minute?: number } = {},
): ControlEvent => ({
	event_id: `e${(made += 1)}`,
	occurred_at: new Date(NOON + minute * MINUTE).toISOString(),
	action,
	object_type: '',
	object_id,
	actor: 'user:ada',
	extra: {},
	...rest,
});
const table = (action: string, name: string, minute = 0): ControlEvent =>
	event(action, `table:${name}`, { object_name: `wh$raw$${name}`, minute });

const said = (events: readonly ControlEvent[]): string[] =>
	linesOf(settled(events.map(changeOf))).map((line) => textOf(sentenceOf(line.changes, names)));

describe('linesOf', () => {
	test('joins one person’s changes of one act in one place, over what others did meanwhile', () => {
		expect(
			said([
				table('table_created', 'a', 0),
				table('table_created', 'b', 9),
				{ ...table('table_dropped', 'x', 10), actor: 'user:bo' },
				table('table_created', 'c', 18),
			]),
		).toEqual(['ada created 3 tables in wh › raw', 'bo dropped the table wh › raw › x']);
	});

	test.each([
		['a pause of more than ten minutes', table('table_created', 'b', 11)],
		['another person', { ...table('table_created', 'b', 1), actor: 'user:bo' }],
		['another place', { ...table('table_created', 'b', 1), object_name: 'wh$gold$b' }],
	])('does not join over %s', (_, second) => {
		expect(said([table('table_created', 'a', 0), second])).toHaveLength(2);
	});

	test('does not join over midnight, so that each day counts its own changes', () => {
		const late = 12 * 60 - 1;
		expect(
			said([table('table_created', 'a', late), table('table_created', 'b', late + 2)]),
		).toHaveLength(2);
	});

	test.each<[string, ControlEvent[], string]>([
		[
			'one level on several objects',
			['a', 'b'].map((n) => given('reader', `namespace:${n}`)),
			'ada gave reader to bo on 2 namespaces',
		],
		[
			'several levels on one object',
			['reader', 'writer'].map((level) => given(level, 'warehouse:wh')),
			'ada gave writer and reader to bo on the warehouse wh',
		],
		[
			'more levels than are named',
			['reader', 'writer', 'owner', 'tagger'].map((level) => given(level, 'warehouse:wh')),
			'ada gave 4 levels of access to bo on the warehouse wh',
		],
		[
			'the same thing again',
			[1, 2].map((v) => tagMoved(v)),
			'ada moved the tag live on the table wh › raw › t, 2 times',
		],
	])('words %s', (_, events, words) => {
		const later = events.map((e, i) => ({ ...e, occurred_at: new Date(NOON + i).toISOString() }));
		expect(said(later)).toEqual([words]);
	});
});

function given(relation: string, object: string): ControlEvent {
	return event('grant_added', object, { extra: { relation, subject: 'user:bo' } });
}
function tagMoved(version: number): ControlEvent {
	return event('table_tag_updated', 'table:t', {
		object_name: 'wh$raw$t',
		extra: { tag: 'live', version },
	});
}

const revoked = (object: string, extra: Record<string, unknown>): ControlEvent =>
	event('grant_revoked', object, { extra: { relation: 'admin', subject: 'user:bo', ...extra } });

test.each<[string, ControlEvent[], ControlEvent, string]>([
	[
		'project_created',
		[
			event('grant_added', 'project:p', {
				extra: { relation: 'admin', subject: 'user:bo', reason: 'project_created' },
			}),
		],
		event('project_created', 'project:p'),
		'ada gave admin to bo on the project p, because the project was created',
	],
	[
		'project_deleted, on a role of the project',
		[revoked('role:r', { reason: 'project_deleted' })],
		event('role_deleted', 'role:r'),
		'ada took admin from bo on the role r, because the project was deleted',
	],
	[
		'role_deleted, on what the role held',
		[revoked('warehouse:wh', { reason: 'role_deleted', subject: 'role:r#assignee' })],
		event('role_deleted', 'role:r'),
		'ada took admin from the role r on the warehouse wh, because the role was deleted',
	],
	[
		'trash_expired, which ends every grant on the object',
		['user:bo', 'user:cyd'].map((subject) =>
			revoked('table:t', { reason: 'trash_expired', subject }),
		),
		event('table_purged', 'table:t'),
		'ada took away everyone’s access to the table t, because the time in the trash ran out',
	],
])('a grant with the reason %s is told only without its cause', (_, grants, cause, alone) => {
	expect(said(grants)).toEqual([alone]);
	expect(settled([...grants, cause].map(changeOf)).map((c) => c.key)).toEqual([cause.event_id]);
});

test('hours follow each other without a gap, and a longer list counts days or weeks', () => {
	const now = NOON + 30 * MINUTE;
	const spans = spansFrom(NOON - 125 * MINUTE, now);
	expect(countIn(spans, [NOON - 125 * MINUTE, NOON, now])).toEqual([1, 0, 0, 2]);
	expect(spans.map((s) => spanInWords(s, now))).toEqual([
		'Wed 10 May, 09:00 to 10:00',
		'Wed 10 May, 10:00 to 11:00',
		'Wed 10 May, 11:00 to 12:00',
		'Wed 10 May, 12:00 to 13:00',
	]);
	expect(spans.map(writeSpan).map(readSpan)).toEqual(spans);
	expect(readSpan('yesterday')).toBeNull();

	const days = spansFrom(new Date(2023, 4, 5, 23).getTime(), now);
	expect(days.map((s) => spanInWords(s, now))).toEqual([
		'Fri 5 May',
		'Sat 6 May',
		'Sun 7 May',
		'Mon 8 May',
		'Tue 9 May',
		'Wed 10 May',
	]);
	const weeks = spansFrom(new Date(2022, 11, 28).getTime(), now);
	expect(spanInWords(weeks[0]!, now)).toBe('Mon 26 Dec 2022 to Sun 1 Jan');
	expect(weeks).toHaveLength(20);
});

afterEach(() => vi.unstubAllEnvs());

test('the hour that comes twice when the clocks go back is two bars, told apart in words', () => {
	vi.stubEnv('TZ', 'Europe/Stockholm');
	const moments = ['00:30', '01:10', '01:40'].map((time) => Date.parse(`2023-10-29T${time}:00Z`));
	const spans = spansFrom(moments[0]!, moments[2]!);
	expect(countIn(spans, moments)).toEqual([1, 2]);
	expect(spans.map((s) => spanInWords(s, NOON))).toEqual([
		'Sun 29 Oct, 02:00 CEST to 02:00 CET',
		'Sun 29 Oct, 02:00 CET to 03:00 CET',
	]);
});

const T = { object_name: 'wh$raw$t' };
const N = { object_name: 'wh$raw' };
const IN_P = { project: 'p', name: 'keepers' };

/** One event for each shape of sentence, and what it says after who did it. */
test.each<[action: string, object: string, rest: Partial<ControlEvent>, words: string]>([
	[
		'grant_added',
		'namespace:n',
		{ ...N, extra: { relation: 'manage_grants', subject: 'user:bo' } },
		'gave grant manager to bo on the namespace wh › raw',
	],
	[
		'grant_revoked',
		'role:r',
		{ extra: { relation: 'assignee', subject: 'user:bo', project: 'p' } },
		'took bo out of the role r',
	],
	['project_created', 'project:p', {}, 'created the project p'],
	[
		'namespace_dropped',
		'namespace:n',
		{ ...N, extra: { cascade: true, recoverable: false } },
		'dropped the namespace wh › raw and everything in it for good',
	],
	[
		'namespace_labelled',
		'namespace:n',
		{ ...N, extra: { label: 'secrecy', value: 'high' } },
		'put the label secrecy (high) on the namespace wh › raw',
	],
	[
		'table_renamed',
		'table:t',
		{ ...T, extra: { from: 'wh$raw$old', to: 'wh$raw$t' } },
		'renamed the table wh › raw › old to wh › raw › t',
	],
	[
		'table_tag_created',
		'table:t',
		{ ...T, extra: { tag: 'live', version: 3 } },
		'created the tag live on the table wh › raw › t at v3',
	],
	[
		'table_tag_updated',
		'table:t',
		{ ...T, extra: { tag: 'live', version: 4 } },
		'moved the tag live on the table wh › raw › t to v4',
	],
	[
		'table_branch_created',
		'table:t',
		{ ...T, extra: { branch: 'try', restored: true } },
		'restored the branch try on the table wh › raw › t',
	],
	[
		'erasure_release_scheduled',
		'table:t',
		{ ...T, extra: { release_id: 'x', due_at: '2099-01-02T10:00:00Z' } },
		'set a date to delete the tags and branches that still hold erased rows of the table wh › raw › t, for 2099-01-02T10:00:00Z',
	],
	['principal_deleted', 'user:bo', {}, 'took bo off the estate'],
	['role_created', 'role:r', { extra: IN_P }, 'created the role keepers in the project p'],
	[
		'role_updated',
		'role:r',
		{ extra: { ...IN_P, before: 'curate', after: 'keep' } },
		'changed the description of the role keepers in the project p to “keep”',
	],
	[
		'role_updated',
		'role:r',
		{ extra: { ...IN_P, before: 'curate', after: null } },
		'removed the description of the role keepers in the project p',
	],
	[
		'label_defined',
		'label:l',
		{ extra: { project: 'p', name: 'secrecy', renamed_from: 'level' } },
		'renamed the label level in the project p to secrecy',
	],
])('%s on %s with %j reads as a sentence', (action, object, rest, words) => {
	expect(said([event(action, object, rest)])).toEqual([`ada ${words}`]);
});

/** One commit of the feed for each shape of sentence, and what it says after who did it. */
test.each<[Partial<Commit>, words: string]>([
	[
		{ operation: 'insert', version: 7, branch: 'try' },
		'added rows to wh › raw › t on the branch try',
	],
	[{ operation: 'drop_table' }, 'dropped the table wh › raw › t'],
	[
		{ operation: 'rename_table', renamedFrom: 'wh$raw$old' },
		'renamed the table wh › raw › old to wh › raw › t',
	],
	[{ operation: 'expire_versions', failed: true }, 'could not finish its work on wh › raw › t'],
])('a commit of the feed with %j reads as a sentence', (commit, words) => {
	const change = changeOfFeed({
		seq: 1,
		id: 'e1',
		at: new Date(NOON).toISOString(),
		failed: false,
		operation: '',
		tables: ['wh$raw$t'],
		uuid: 't',
		version: null,
		branch: null,
		author: 'ada',
		renamedFrom: null,
		...commit,
	});
	expect(change && textOf(sentenceOf([change], names))).toBe(`ada ${words}`);
});

test('an action the console does not know still shows, and the catalog acts under its own name', () => {
	expect(
		said([
			event('table_frozen_solid', 'table:t', T),
			event('grant_added', 'warehouse:wh', {
				actor: null,
				extra: { relation: 'managed_access', subject: 'user:*' },
			}),
		]).toSorted(),
	).toEqual([
		'The catalog turned managed access on for the warehouse wh',
		'ada: table frozen solid, wh › raw › t',
	]);
});
