import { plural } from '#lib/plural.ts';

export interface SchemaField {
	name: string;
	type?: unknown;
	nullable?: boolean;
	metadata?: Record<string, string>;
}

/** A column's type as the catalog sends it. */
interface SentType {
	type: string;
	/** What it holds: the fields of a struct, the item of a list, the entries of a map. */
	fields: SchemaField[];
	/** The size of a list or a value of fixed size; of a decimal, its digits and its scale in one number. */
	length: number | undefined;
}

function sent({ type }: SchemaField): SentType {
	if (type === null || typeof type !== 'object' || !('type' in type))
		return { type: String(type ?? '—'), fields: [], length: undefined };
	const { type: name, fields, length } = type as { type: unknown } & Partial<SentType>;
	return { type: String(name), fields: fields ?? [], length };
}

const extensionOf = (field: SchemaField): string | undefined =>
	field.metadata?.['ARROW:extension:name'];

/** Whether a column is one of Lance's blob columns, whose bytes lie in files of their own. The catalog's answer to a query
 *  marks it another way than its description of the table. */
export const isBlobColumn = (field: SchemaField): boolean =>
	extensionOf(field) === 'lance.blob.v2' || field.metadata?.['lance-encoding:blob'] === 'true';

/** What the column itself is classified as, such as `pii`. */
export const classificationOf = (field: SchemaField): string | undefined =>
	field.metadata?.['rask.classification'];

/** The paths of the classified columns, those inside another included. */
export function classifiedColumns(fields: readonly SchemaField[], above = ''): string[] {
	return fields.flatMap((field) => {
		const path = `${above}${field.name}`;
		const inside = classifiedColumns(sent(field).fields, `${path}.`);
		return classificationOf(field) === undefined ? inside : [path, ...inside];
	});
}

const SHORT_EXTENSIONS: Readonly<Record<string, string>> = {
	'lance.json': 'json',
	'arrow.json': 'json',
	'arrow.uuid': 'uuid',
};

/** A type that holds no other: `decimal128(38, 9)`, `timestamp[us, UTC]`. */
function plainName({ type, length }: SentType): string {
	if (type.startsWith('decimal') && length !== undefined) {
		const digits = Math.round(length / 1000);
		return `${type}(${digits}, ${length - digits * 1000})`;
	}
	// `timestamp:us:UTC`, `duration:s`; microseconds without a zone come as the bare word.
	const [name = type, unit = 'us', ...zone] = type.split(':');
	if (name === 'timestamp' || name === 'duration') {
		const at = zone.join(':');
		return `${name}[${unit}${at === '' || at === '-' ? '' : `, ${at}`}]`;
	}
	return length === undefined ? type : `${type}(${length})`;
}

const NUMBERS = /^(u?int|float)\d+$/;

/** A column's type in a few words: `struct · 4 fields`, `vector<float32, 768>`, `file`. */
export function shortType(field: SchemaField): string {
	if (isBlobColumn(field)) return 'file';
	const extension = SHORT_EXTENSIONS[extensionOf(field) ?? ''];
	if (extension !== undefined) return extension;
	const own = sent(field);
	const [item] = own.fields;
	if (own.type === 'struct') return `struct · ${plural(own.fields.length, 'field')}`;
	if (own.type === 'map' && item)
		return `map<${sent(item)
			.fields.map((part) => shortType(part))
			.join(', ')}>`;
	if (own.type === 'fixed_size_list' && item)
		return `${NUMBERS.test(sent(item).type) ? 'vector' : 'list'}<${shortType(item)}, ${own.length}>`;
	if (item) return `${own.type}<${shortType(item)}>`;
	return plainName(own);
}

function lines(field: SchemaField, depth: number): string[] {
	const own = sent(field);
	const extension = extensionOf(field);
	const name =
		own.fields.length > 0 && own.length !== undefined
			? `${own.type}(${own.length})`
			: plainName(own);
	const said = [
		'  '.repeat(depth),
		depth > 0 ? `${field.name}: ` : '',
		name,
		extension === undefined ? '' : ` (${extension})`,
		depth > 0 && field.nullable === false ? ', not null' : '',
	].join('');
	return [said, ...own.fields.flatMap((part) => lines(part, depth + 1))];
}

/** A column's type with everything it holds, one field to a line. */
export const wholeType = (field: SchemaField): string => lines(field, 0).join('\n');

/** The fields that open beneath a column: a struct's own, and those of the struct a list holds. */
export function nestedFields(field: SchemaField): SchemaField[] {
	if (isBlobColumn(field)) return [];
	const own = sent(field);
	if (own.type === 'struct') return own.fields;
	const [item] = own.fields;
	return item === undefined ? [] : nestedFields(item);
}
