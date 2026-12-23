import {
	DataType,
	DateDay,
	Decimal,
	DurationSecond,
	Field,
	FixedSizeBinary,
	FixedSizeList,
	Float32,
	Int32,
	Float64,
	Int64,
	List,
	makeData,
	Struct,
	TimeNanosecond,
	TimestampMicrosecond,
	TimestampNanosecond,
	Utf8,
	Vector,
	vectorFromArray,
	type Data,
} from 'apache-arrow';
import { describe, expect, it } from 'vitest';
import { exactly, valueText } from './value-text.ts';

const field = (type: DataType, extension?: string): Field =>
	new Field('c', type, true, new Map(extension ? [['ARROW:extension:name', extension]] : []));

/** The text of a column's first value. */
const first = (data: Data, extension?: string) =>
	valueText(field(data.type, extension), exactly(new Vector([data])).get(0));

/** A decimal's 32-bit words, the lowest first. */
const words = (value: bigint): Uint32Array =>
	new Uint32Array(
		new BigUint64Array([BigInt.asUintN(64, value), BigInt.asUintN(64, value >> 64n)]).buffer,
	);

const day = (days: number) => makeData({ type: new DateDay(), data: new Int32Array([days]) });
const moment = (zone: string | null, value = 1_705_314_600_123_456n) =>
	makeData({ type: new TimestampMicrosecond(zone), data: new BigInt64Array([value]) });

describe('valueText', () => {
	it.each([
		[
			'a whole number of 64 bits',
			vectorFromArray([2n ** 53n + 1n], new Int64()),
			'9007199254740993',
		],
		['a 32-bit float', vectorFromArray([0.1], new Float32()), '0.1'],
		['a 64-bit float', vectorFromArray([0.1 + 0.2], new Float64()), '0.30000000000000004'],
	])('gives every digit of %s and no more', (_, vector, text) => {
		expect(first(vector.data[0] as Data).short).toBe(text);
	});

	it.each([
		['a scale', new Decimal(9, 38, 128), -1_500_000_000n, '-1.500000000'],
		['a negative scale', new Decimal(-2, 10, 128), 12n, '1200'],
	])('gives a decimal of %s exactly', (_, type, value, text) => {
		expect(first(makeData({ type, data: words(value) })).short).toBe(text);
	});

	it.each([
		['a day before 1970', day(-1), '1969-12-31'],
		['a day no calendar here reaches', day(2 ** 31 - 1), 'day 2147483647 from 1970'],
		[
			'a time of day',
			makeData({ type: new TimeNanosecond(), data: new BigInt64Array([37_800_123_456_000n]) }),
			'10:30:00.123456',
		],
		[
			'a moment to its last nanosecond',
			makeData({
				type: new TimestampNanosecond(null),
				data: new BigInt64Array([1_705_314_600_123_456_789n]),
			}),
			'2024-01-15 10:30:00.123456789',
		],
		['a moment in UTC', moment('UTC'), '2024-01-15 10:30:00.123456 UTC'],
		['a moment in a named zone', moment('Europe/Stockholm'), '2024-01-15 11:30:00.123456 +01:00'],
		['a moment in a zone behind UTC', moment('-02:30', 0n), '1969-12-31 21:30:00 -02:30'],
		['a moment in a zone nobody knows', moment('Mars/Base', 0n), '1970-01-01 00:00:00 UTC'],
		[
			'a duration below zero',
			makeData({ type: new DurationSecond(), data: new BigInt64Array([-90_061n]) }),
			'-1 day 01:01:01',
		],
	])('writes out %s', (_, data, text) => {
		expect(first(data).short).toBe(text);
	});

	it.each([
		['a UUID', 'arrow.uuid', '01234567-89ab-cdef-0123-456789abcdef'],
		['bytes', undefined, '0123456789abcdef0123456789abcdef'],
	])('writes %s in base 16', (_, extension, text) => {
		const bytes = Uint8Array.from(
			{ length: 16 },
			(__, i) => ((2 * i) % 16) * 16 + ((2 * i + 1) % 16),
		);
		const data = makeData({ type: new FixedSizeBinary(16), data: bytes });
		expect(first(data, extension)).toMatchObject({ short: text, code: true });
	});

	it('writes a value that holds others as JSON, and lays the whole of it out', () => {
		const item = new Struct([
			new Field('id', new Int64(), true),
			new Field('name', new Utf8(), true),
		]);
		const vector = vectorFromArray(
			[
				[
					{ id: 2n ** 53n + 1n, name: 'a "b"' },
					{ id: null, name: null },
				],
			],
			new List(new Field('item', item, true)),
		);
		const text = first(vector.data[0] as Data);
		expect(text.short).toBe(
			'[{"id": 9007199254740993, "name": "a \\"b\\""}, {"id": null, "name": null}]',
		);
		expect(text.whole()).toBe(
			'[\n  {\n    "id": 9007199254740993,\n    "name": "a \\"b\\""\n  },\n  {\n    "id": null,\n    "name": null\n  }\n]',
		);
	});

	const fractions = new Field('item', new Float32(), true);
	const wholeNumbers = new Field('item', new Int32(), true);
	it.each([
		['a vector', new FixedSizeList(5, fractions), 0.123456, '[0.1235, 1, 2, 3, …]'],
		['a list, and its length', new List(fractions), 0.123456, '[0.1235, 1, 2, 3, …] 5 numbers'],
		[
			'a list of whole numbers as they are',
			new List(wholeNumbers),
			123456,
			'[123456, 1, 2, 3, …] 5 numbers',
		],
	])('shows the head of %s', (_, type, number, short) => {
		const text = first(vectorFromArray([[number, 1, 2, 3, 4]], type).data[0] as Data);
		expect(text).toMatchObject({ short, cut: true });
		expect(text.whole()).toBe(`[${number}, 1, 2, 3, 4]`);
	});

	it.each([
		['fits', 'a'.repeat(80), false, false],
		['is one character too long', 'a'.repeat(81), true, false],
		['has two lines', 'a\nb', true, false],
		['is JSON', '{"n": 12345678901234567890}', false, true],
		['only begins like JSON', '[sic] a note', false, false],
	])('says of a text that %s whether it is cut, and whether it is code', (_, text, cut, code) => {
		const { data } = vectorFromArray([text], new Utf8());
		expect(first(data[0] as Data)).toMatchObject({ short: text, cut, code });
	});
});
