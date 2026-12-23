// A table's values as text, exact to the last digit.
import {
	DataType,
	Int64,
	TimeUnit,
	Vector,
	type Data,
	type Field,
	type MapRow,
	type StructRow,
} from 'apache-arrow';

const PER_SECOND: Readonly<Record<TimeUnit, bigint>> = {
	[TimeUnit.SECOND]: 1n,
	[TimeUnit.MILLISECOND]: 1_000n,
	[TimeUnit.MICROSECOND]: 1_000_000n,
	[TimeUnit.NANOSECOND]: 1_000_000_000n,
};
const DAY_SECONDS = 86_400n;
/** The furthest day from 1970 that a JavaScript date holds. */
const LAST_DAY = 100_000_000n;

function wholeMoments(data: Data): Data {
	if (DataType.isTimestamp(data.type)) return data.clone(new Int64());
	return data.clone(
		data.type,
		data.offset,
		data.length,
		data.nullCount,
		undefined,
		data.children.map(wholeMoments),
	);
}

/** A column whose values {@link valueText} takes. apache-arrow answers a timestamp as a fraction of milliseconds, which has
 *  no room for the last digits of a nanosecond one, so here each is the whole number it is stored as. */
export const exactly = (vector: Vector): Vector => new Vector(vector.data.map(wholeMoments));

/** Whole numbers, fractions and decimals. */
export const isNumber = (type: DataType): boolean =>
	DataType.isInt(type) || DataType.isFloat(type) || DataType.isDecimal(type);

/** The fewest digits that are this number and no other of its width: a 32-bit 0.1 is not 0.10000000149011612. */
function floatText(value: number, narrow: boolean): string {
	if (narrow && Number.isFinite(value))
		for (let digits = 1; digits < 9; digits++) {
			const shorter = Number(value.toPrecision(digits));
			if (Math.fround(shorter) === value) return String(shorter);
		}
	return String(value);
}

/** A decimal from its 32-bit words, the lowest first, in two's complement. */
function decimalText(words: Uint32Array, scale: number): string {
	const bits = words.reduceRight((sum, word) => (sum << 32n) | BigInt(word), 0n);
	const value = BigInt.asIntN(words.length * 32, bits);
	if (scale <= 0) return String(value * 10n ** BigInt(-scale));
	const digits = String(value < 0n ? -value : value).padStart(scale + 1, '0');
	return `${value < 0n ? '-' : ''}${digits.slice(0, -scale)}.${digits.slice(-scale)}`;
}

/** The quotient and a remainder that is never negative, so that a moment before 1970 lies in the day it was in. */
function split(value: bigint, by: bigint): [bigint, bigint] {
	const rest = ((value % by) + by) % by;
	return [(value - rest) / by, rest];
}

const two = (n: bigint): string => String(n).padStart(2, '0');

/** `10:30:00.123456` */
function clockText(ofDay: bigint, unit: TimeUnit): string {
	const [seconds, part] = split(ofDay, PER_SECOND[unit]);
	const places = String(PER_SECOND[unit]).length - 1;
	const fraction = part === 0n ? '' : `.${String(part).padStart(places, '0').replace(/0+$/, '')}`;
	return `${two(seconds / 3600n)}:${two((seconds / 60n) % 60n)}:${two(seconds % 60n)}${fraction}`;
}

/** `2024-01-15` */
const dayText = (days: bigint): string =>
	days > LAST_DAY || days < -LAST_DAY
		? `day ${days} from 1970`
		: (new Date(Number(days) * 86_400_000).toISOString().split('T')[0] ?? '');

const OFFSET = /([+-])(\d{2}):?(\d{2})(?::(\d{2}))?$/;
const zones = new Map<string, Intl.DateTimeFormat | null>();

function zoneNamed(name: string): Intl.DateTimeFormat | null {
	try {
		return new Intl.DateTimeFormat('en-GB', { timeZone: name, timeZoneName: 'longOffset' });
	} catch {
		// Arrow lets a writer name any zone, and the browser does not know them all.
		return null;
	}
}

/** How far ahead of UTC a zone, by its name or as an offset, is at a moment, in seconds; 0 for one nobody knows. */
function ahead(zone: string, seconds: bigint): bigint {
	if (!zones.has(zone)) zones.set(zone, OFFSET.test(zone) ? null : zoneNamed(zone));
	const parts = zones.get(zone)?.formatToParts(new Date(Number(seconds) * 1000));
	const offset = parts?.find((part) => part.type === 'timeZoneName')?.value ?? zone;
	const [, sign, hours = '0', minutes = '0', rest = '0'] = OFFSET.exec(offset) ?? [];
	const size = BigInt(hours) * 3600n + BigInt(minutes) * 60n + BigInt(rest);
	return sign === '-' ? -size : size;
}

/** `2024-01-15 11:30:00 +01:00` in the zone its column names, and without one where it names none. */
function momentText(value: bigint, unit: TimeUnit, zone: string): string {
	const day = DAY_SECONDS * PER_SECOND[unit];
	if (value > LAST_DAY * day || value < -LAST_DAY * day) return String(value);
	const offset = zone === '' ? 0n : ahead(zone, split(value, PER_SECOND[unit])[0]);
	const [days, ofDay] = split(value + offset * PER_SECOND[unit], day);
	const local = `${dayText(days)} ${clockText(ofDay, unit)}`;
	if (zone === '') return local;
	if (offset === 0n) return `${local} UTC`;
	const size = clockText(offset < 0n ? -offset : offset, TimeUnit.SECOND);
	return `${local} ${offset < 0n ? '-' : '+'}${size.replace(/:00$/, '')}`;
}

/** `1 day 01:00:00` */
function durationText(value: bigint, unit: TimeUnit): string {
	const [days, rest] = split(value < 0n ? -value : value, DAY_SECONDS * PER_SECOND[unit]);
	const whole = days === 0n ? '' : `${days} ${days === 1n ? 'day' : 'days'} `;
	return `${value < 0n ? '-' : ''}${whole}${clockText(rest, unit)}`;
}

const extensionOf = (field: Field): string | undefined =>
	field.metadata.get('ARROW:extension:name');

/** Its digits in base 16, set apart as a UUID's are where it is one. */
function bytesText(bytes: Uint8Array, field: Field): string {
	const digits = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
	return extensionOf(field) === 'arrow.uuid'
		? digits.replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-')
		: digits;
}

/** A field's type, and that of the values a dictionary encodes. */
const typeOf = ({ type }: Field): DataType =>
	DataType.isDictionary(type) ? (type.dictionary as DataType) : (type as DataType);

/** The text of a value that holds no other. */
function plainText(field: Field, value: unknown): string {
	const type = typeOf(field);
	if (DataType.isFloat(type)) return floatText(value as number, type.precision < 2);
	if (DataType.isDecimal(type)) return decimalText(value as Uint32Array, type.scale);
	if (DataType.isDate(type)) return dayText(split(BigInt(value as number), 86_400_000n)[0]);
	if (DataType.isTime(type)) return clockText(BigInt(value as number | bigint), type.unit);
	if (DataType.isTimestamp(type))
		return momentText(value as bigint, type.unit, type.timezone ?? '');
	if (DataType.isDuration(type)) return durationText(value as bigint, type.unit);
	if (value instanceof Uint8Array) return bytesText(value, field);
	return String(value);
}

const childrenOf = (field: Field): readonly Field[] => typeOf(field).children ?? [];

/** A value as JSON on one line. Numbers keep every digit, which `JSON.stringify` has no way to do for a big one. */
function json(field: Field, value: unknown): string {
	if (value === null || value === undefined) return 'null';
	const type = typeOf(field);
	const [item, ...others] = childrenOf(field);
	if (value instanceof Vector && item !== undefined)
		return `[${Array.from(value, (held: unknown) => json(item, held)).join(', ')}]`;
	if (DataType.isStruct(type) && item !== undefined) {
		const held = [item, ...others];
		const parts = Array.from(value as StructRow, ([name, part], i) => {
			const own = held[i] ?? item;
			return `${JSON.stringify(name)}: ${json(own, part)}`;
		});
		return `{${parts.join(', ')}}`;
	}
	if (DataType.isMap(type) && item !== undefined) {
		const [key, held] = childrenOf(item);
		const parts = Array.from(value as MapRow, ([name, part]: [unknown, unknown]) =>
			key === undefined || held === undefined
				? ''
				: `${JSON.stringify(plainText(key, name))}: ${json(held, part)}`,
		);
		return `{${parts.join(', ')}}`;
	}
	const text = plainText(field, value);
	return DataType.isBool(type) || (isNumber(type) && /\d$/.test(text))
		? text
		: JSON.stringify(text);
}

const TOKENS = /"[^"\\]*(?:\\.[^"\\]*)*"|[{}[\],:]|[^\s"{}[\],:]+/g;

/** JSON over several lines, each value left as it was written: a parser would round a big number. A list of plain values
 *  stays on one line. */
function laidOut(written: string): string {
	const tokens = written.match(TOKENS) ?? [];
	/** Of each object or list that is open, whether its parts stand on lines of their own. */
	const open: boolean[] = [];
	const nextLine = (): string => `\n${'  '.repeat(open.filter(Boolean).length)}`;
	let out = '';
	for (const [i, token] of tokens.entries()) {
		const next = tokens[i + 1] ?? '';
		if (token === '{' || token === '[') {
			const apart = token === '{' ? next !== '}' : next === '{' || next === '[';
			open.push(apart);
			out += apart ? token + nextLine() : token;
		} else if (token === '}' || token === ']') out += (open.pop() ? nextLine() : '') + token;
		else if (token === ',') out += open.at(-1) ? `,${nextLine()}` : ', ';
		else out += token === ':' ? ': ' : token;
	}
	return out;
}

function parses(text: string): boolean {
	try {
		JSON.parse(text);
		return true;
	} catch {
		return false;
	}
}

export type ValueText = {
	/** What its cell shows. */
	short: string;
	/** Whether `short` leaves something out. */
	cut: boolean;
	/** JSON, or a binary value's digits. */
	code: boolean;
	/** All of it, for a window of its own. */
	whole: () => string;
};

/** A text of more characters does not fit the two lines a cell has for it. */
const CELL_CHARACTERS = 80;
/** A list of more numbers shows this many and its length. */
const LIST_HEAD = 4;

const inCell = (text: string, code: boolean, whole: () => string): ValueText => ({
	// More than two lines hold, so that the cell ends in an ellipsis of its own.
	short: text.slice(0, 2 * CELL_CHARACTERS),
	cut: text.length > CELL_CHARACTERS || text.includes('\n'),
	code,
	whole,
});

/** The text of a value that is not null. */
export function valueText(field: Field, value: unknown): ValueText {
	const [item] = childrenOf(field);
	if (value instanceof Vector && item && value.length > LIST_HEAD && isNumber(typeOf(item))) {
		const fractions = DataType.isFloat(typeOf(item));
		const head = Array.from({ length: LIST_HEAD }, (_, i): string => {
			const held: unknown = value.get(i);
			// Four digits are enough to see what kind of numbers they are. A whole number can be an id, and stays as it is.
			return fractions && typeof held === 'number'
				? String(Number(held.toPrecision(4)))
				: json(item, held);
		});
		// Where every list is of one length, the column's type says it.
		const length = DataType.isFixedSizeList(typeOf(field)) ? '' : ` ${value.length} numbers`;
		return {
			short: `[${head.join(', ')}, …]${length}`,
			cut: true,
			code: true,
			whole: () => json(field, value),
		};
	}
	if (item !== undefined) {
		const written = json(field, value);
		return inCell(written, true, () => laidOut(written));
	}
	const text = plainText(field, value);
	const isJson = extensionOf(field) === 'arrow.json' || (/^\s*[[{]/.test(text) && parses(text));
	return inCell(text, isJson || value instanceof Uint8Array, () => (isJson ? laidOut(text) : text));
}
