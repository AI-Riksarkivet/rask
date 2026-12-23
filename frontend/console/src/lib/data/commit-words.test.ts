import { describe, expect, it } from 'vitest';
import { didWords, filesMerged, kindOf, versionsInWords } from './commit-words.ts';

const row = (operation: string | null, more: Record<string, unknown>) => ({
	version: 5,
	timestamp: '2026-12-23T10:00:00Z',
	operation,
	...more,
});

describe('didWords', () => {
	it.each([
		['touched no file', 0, 'No rows changed'],
		['rewrote a file', 1, 'Rows changed'],
	])('says of an update that %s what it did', (_, files, words) => {
		const update = row('Update', {
			updated_fragments: files,
			new_fragments: files,
			removed_fragment_ids: 0,
		});
		expect(didWords(update)).toBe(words);
	});

	it.each([
		['wrote other values into a column', undefined, 'Rows changed'],
		['wrote a column’s files again', false, 'Files written again'],
	])('says of a replacement that %s what it did', (_, data_change, words) => {
		expect(didWords(row('DataReplacement', { data_change, replacements: 2 }))).toBe(words);
	});
});

describe('filesMerged', () => {
	it.each([
		[
			'the version that only reserves numbers',
			{ operation: 'ReserveFragments' },
			'It has 3 files, as many as v4. A compaction writes two versions, and the first only reserves numbers for the files that the second writes. The rows and the columns are the same.',
		],
		[
			'a rewrite into as many files',
			{ operation: 'Rewrite' },
			'Files were written again. It has 3 files, as many as v4. The rows and the columns are the same.',
		],
		[
			'a column’s files written again',
			{ operation: 'DataReplacement', data_change: false, replacements: 1 },
			'1 file was written again. The rows and the columns are the same.',
		],
	])('tells %s', (_, { operation, ...more }, words) => {
		const version = row(operation, { files: 3, files_changed: 0, ...more });
		expect(kindOf(version)).toBe('compacted');
		expect(filesMerged(version)).toBe(words);
	});
});

describe('versionsInWords', () => {
	it.each([
		['a pair', [2, 1], 'v1 and v2'],
		['a run', [1, 2, 3, 7], 'v1 to v3 and v7'],
		[
			'more than twelve in no run',
			Array.from({ length: 14 }, (_, i) => 2 * i + 1),
			'v1, v3, v5, v7, v9, v11, v13, v15, v17, v19, v21, v23 and 2 more',
		],
	])('names %s', (_, versions, words) => {
		expect(versionsInWords(versions)).toBe(words);
	});
});
