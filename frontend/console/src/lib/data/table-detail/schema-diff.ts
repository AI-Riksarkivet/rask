// The difference between a table's schema at two versions, as rows the design system's diff table draws.
// Fields are matched by name: Lance keeps a field's id across a rename, but the describe door answers the
// Arrow schema without ids, so a rename shows as one field removed and one added.
import type { DiffRow } from '@riksarkivet/ui/diff-table';
import { typeName, type SchemaField } from './type-name';

/** A field's type as one line: its Arrow type, and "nullable" when it may hold nulls. */
function describeField(field: SchemaField): string {
	return `${typeName(field.type)}${field.nullable ? ', nullable' : ''}`;
}

/** What changed from `before` to `after`: each field removed, added, or changed in type or nullability, in the
 *  order the fields stand in (`after`'s order, then what only `before` had). */
export function schemaDiff(
	before: readonly SchemaField[],
	after: readonly SchemaField[],
): DiffRow[] {
	const old = new Map(before.map((field) => [field.name, field]));
	const now = new Set(after.map((field) => field.name));
	const rows: DiffRow[] = [];
	for (const field of after) {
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
	for (const field of before) {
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
