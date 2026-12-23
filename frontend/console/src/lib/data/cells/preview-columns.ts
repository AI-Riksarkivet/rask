import { DataType, type Field, type StructRow, type Table, type Vector } from 'apache-arrow';
import { isBlobColumn, type SchemaField } from '../table-detail/type-name.ts';
import { CellFile, type CellPlace } from './cell-file.svelte.ts';
import { describedField } from './described-field.ts';
import { exactly } from './value-text.ts';

export type PreviewColumn = {
	/** Its type in the catalog's words. */
	described: SchemaField;
	field: Field;
	values: Vector;
	/** One for each row, `null` where the row holds none; `null` for a column that holds no files. */
	files: readonly (CellFile | null)[] | null;
};

/** The `kind` of a blob whose bytes lie at an address outside the table. Its size may be left out. */
const EXTERNAL = 3;

/** The file behind what a query answers in place of a blob's bytes. A blob that is null is a null descriptor, or in some
 *  tables one whose `kind` is null (`lance_docs/lance/format/table/blob.md`). */
function blobFile(descriptor: StructRow | null, place: CellPlace): CellFile | null {
	const { kind, size } = (descriptor?.toJSON() ?? { kind: null }) as Record<string, unknown>;
	if (kind === null) return null;
	const known = typeof size === 'bigint' && !(kind === EXTERNAL && size === 0n);
	return CellFile.at(place, known ? Number(size) : null);
}

const holdsBytes = (type: DataType): boolean =>
	DataType.isBinary(type) || DataType.isLargeBinary(type) || DataType.isBinaryView(type);

/** The columns of a query's answer. `version` is the one its rows were read at. */
export function previewColumns(
	answer: Table,
	{ table, version }: Pick<CellPlace, 'table' | 'version'>,
): PreviewColumn[] {
	return answer.schema.fields.flatMap((field, at): PreviewColumn[] => {
		const values = answer.getChildAt(at);
		if (values === null) return [];
		const described = describedField(field);
		const { name: column } = field;
		const filesOf = (file: (value: unknown, row: number) => CellFile | null) =>
			Array.from(values, (value: unknown, row) => file(value, row));
		if (isBlobColumn(described)) {
			const files = filesOf((value, row) =>
				blobFile(value as StructRow | null, { table, version, column, row }),
			);
			return [{ described, field, values, files }];
		}
		if (holdsBytes(field.type)) {
			const files = filesOf((value) => (value instanceof Uint8Array ? CellFile.held(value) : null));
			return [{ described, field, values, files }];
		}
		return [{ described, field, values: exactly(values), files: null }];
	});
}
