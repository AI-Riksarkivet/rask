import { describe, expect, it } from 'vitest';
import { nestedFields, shortType, wholeType, type SchemaField } from './type-name.ts';

const field = (name: string, type: unknown, more: Partial<SchemaField> = {}): SchemaField => ({
	name,
	type: typeof type === 'string' ? { type } : type,
	nullable: true,
	...more,
});
const item = (type: unknown): SchemaField => field('item', type);
const marked = (name: string) => ({ metadata: { 'ARROW:extension:name': name } });

const PLACE = field('place', {
	type: 'struct',
	fields: [field('lat', 'float64'), field('lon', 'float64')],
});
const BOXES = field('boxes', {
	type: 'list',
	fields: [item({ type: 'struct', fields: [field('label', 'utf8', { nullable: false }), PLACE] })],
});

describe('shortType', () => {
	it.each([
		['utf8', field('c', 'utf8')],
		// The digits and the scale come in one number.
		['decimal128(38, 9)', field('c', { type: 'decimal128', length: 38_009 })],
		['decimal128(10, -2)', field('c', { type: 'decimal128', length: 9_998 })],
		['timestamp[us]', field('c', 'timestamp')],
		['timestamp[ns]', field('c', 'timestamp:ns:-')],
		['timestamp[us, +02:00]', field('c', 'timestamp:us:+02:00')],
		['fixed_size_binary(4)', field('c', { type: 'fixed_size_binary', length: 4 })],
		[
			'vector<float32, 768>',
			field('c', { type: 'fixed_size_list', length: 768, fields: [item('float32')] }),
		],
		['list<utf8, 2>', field('c', { type: 'fixed_size_list', length: 2, fields: [item('utf8')] })],
		['list<struct · 2 fields>', BOXES],
		['large_list<utf8>', field('c', { type: 'large_list', fields: [item('utf8')] })],
		[
			'map<utf8, int64>',
			field('c', {
				type: 'map',
				fields: [
					field('entries', {
						type: 'struct',
						fields: [field('key', 'utf8'), field('value', 'int64')],
					}),
				],
			}),
		],
		['json', field('c', 'large_binary', marked('lance.json'))],
		['uuid', field('c', { type: 'fixed_size_binary', length: 16 }, marked('arrow.uuid'))],
		[
			'file',
			field('c', { type: 'struct', fields: [field('data', 'binary')] }, marked('lance.blob.v2')),
		],
		['file', field('c', 'large_binary', { metadata: { 'lance-encoding:blob': 'true' } })],
	])('says %s', (words, column) => {
		expect(shortType(column)).toBe(words);
	});
});

it('the whole of a type names everything it holds, a field to a line', () => {
	expect(wholeType(BOXES)).toBe(
		[
			'list',
			'  item: struct',
			'    label: utf8, not null',
			'    place: struct',
			'      lat: float64',
			'      lon: float64',
		].join('\n'),
	);
});

it('the fields beneath a list are those of the struct it holds, and a file has none', () => {
	expect(nestedFields(BOXES).map(({ name }) => name)).toEqual(['label', 'place']);
	const file = field(
		'c',
		{ type: 'struct', fields: [field('data', 'binary')] },
		marked('lance.blob.v2'),
	);
	expect(nestedFields(file)).toEqual([]);
});
