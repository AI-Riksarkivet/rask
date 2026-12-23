import { describe, expect, test } from 'vitest';
import { schemaDiff } from './schema-diff';

describe('a schema diff', () => {
	test('names each field added, removed, or changed in type or nullability, at any depth, and nothing else', () => {
		const lat = { name: 'lat', type: { type: 'float64' }, nullable: true };
		const lon = { ...lat, name: 'lon' };
		const before = [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'score', type: 'float', nullable: true },
			{ name: 'note', type: 'string', nullable: true },
			{ name: 'legacy', type: 'int32', nullable: false },
			{ name: 'place', type: { type: 'struct', fields: [lat] }, nullable: true },
		];
		const after = [
			{ name: 'id', type: 'int64', nullable: false },
			{ name: 'score', type: 'double', nullable: true },
			{ name: 'note', type: 'string', nullable: false },
			{ name: 'caption', type: { type: 'large_string' }, nullable: true },
			{ name: 'place', type: { type: 'struct', fields: [lat, lon] }, nullable: true },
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
			{
				key: 'place',
				label: 'place',
				before: 'struct · 1 field, nullable',
				detail: 'struct · 2 fields, nullable',
				change: 'changed',
			},
			{ key: 'place.lon', label: 'place.lon', detail: 'float64, nullable', change: 'added' },
			{ key: 'legacy', label: 'legacy', detail: 'int32', change: 'removed' },
		]);
	});
});
