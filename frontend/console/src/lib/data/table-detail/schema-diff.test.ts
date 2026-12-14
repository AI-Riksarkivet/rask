import { describe, expect, test } from 'vitest';
import { schemaDiff } from './schema-diff';

describe('a schema diff', () => {
	test('names each field added, removed, or changed in type or nullability, and nothing else', () => {
		const before = [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'score', type: 'float', nullable: true },
			{ name: 'note', type: 'string', nullable: true },
			{ name: 'legacy', type: 'int32', nullable: false },
		];
		const after = [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'score', type: 'double', nullable: true },
			{ name: 'note', type: 'string', nullable: false },
			{ name: 'caption', type: { type: 'large_string' }, nullable: true },
		];
		expect(schemaDiff(before, after)).toEqual([
			{
				key: 'score',
				label: 'score',
				before: 'float, nullable',
				detail: 'double, nullable',
				change: 'changed',
			},
			{
				key: 'note',
				label: 'note',
				before: 'string, nullable',
				detail: 'string',
				change: 'changed',
			},
			{ key: 'caption', label: 'caption', detail: 'large_string, nullable', change: 'added' },
			{ key: 'legacy', label: 'legacy', detail: 'int32', change: 'removed' },
		]);
	});

	test('two equal schemas differ in nothing', () => {
		const fields = [{ name: 'id', type: 'int64', nullable: false }];
		expect(schemaDiff(fields, fields)).toEqual([]);
	});
});
