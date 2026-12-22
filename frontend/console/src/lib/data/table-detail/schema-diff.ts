// The catalog answers a schema without Lance's field ids, so fields are matched by name and a rename shows as one field
// removed and one added.
import type { DiffRow } from '@ui-kit/core/diff-table';
import { typeName, type SchemaField } from './type-name';

function describeField(field: SchemaField): string {
	return `${typeName(field.type)}${field.nullable ? ', nullable' : ''}`;
}

/** The fields added, removed, or changed in type or nullability: `after`'s in their order, then those removed. */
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
