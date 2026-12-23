// The catalog answers a schema without Lance's field ids, so fields are matched by name and a rename shows as one field
// removed and one added.
import type { DiffRow } from '@ui-kit/core/diff-table';
import { nestedFields, shortType, type SchemaField } from './type-name';

function describeField(field: SchemaField): string {
	return `${shortType(field)}${field.nullable ? ', nullable' : ''}`;
}

/** Each field, followed by those it holds, by their paths: `meta`, `meta.source`. */
const flat = (fields: readonly SchemaField[], above = ''): SchemaField[] =>
	fields.flatMap((field) => {
		const name = `${above}${field.name}`;
		return [{ ...field, name }, ...flat(nestedFields(field), `${name}.`)];
	});

/** The fields added, removed, or changed in type or nullability, at any depth: `after`'s in their order, then those
 *  removed. */
export function schemaDiff(
	before: readonly SchemaField[],
	after: readonly SchemaField[],
): DiffRow[] {
	const [older, newer] = [flat(before), flat(after)];
	const old = new Map(older.map((field) => [field.name, field]));
	const now = new Set(newer.map((field) => field.name));
	const rows: DiffRow[] = [];
	for (const field of newer) {
		const was = old.get(field.name);
		if (was === undefined) {
			rows.push({
				key: field.name,
				label: field.name,
				detail: describeField(field),
				change: 'added',
			});
		} else if (describeField(was) !== describeField(field)) {
			rows.push({
				key: field.name,
				label: field.name,
				before: describeField(was),
				detail: describeField(field),
				change: 'changed',
			});
		}
	}
	for (const field of older) {
		if (!now.has(field.name))
			rows.push({
				key: field.name,
				label: field.name,
				detail: describeField(field),
				change: 'removed',
			});
	}
	return rows;
}
