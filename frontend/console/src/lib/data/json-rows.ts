import { Int64, Table, tableToIPC, vectorFromArray, type Vector } from 'apache-arrow';
import * as v from 'valibot';

// JSON rows typed in a form, as Arrow. apache-arrow reads every JSON number as Float64, and a create's first rows
// fix the table's schema, so a column of whole numbers is written as Int64.
//
// This works under the console's CSP only because `patches/apache-arrow@21.2.0.patch` replaces a function that
// apache-arrow compiles at runtime.

const RowsSchema = v.pipe(
	v.array(v.record(v.string(), v.unknown()), 'expected a JSON array of row objects'),
	v.minLength(1, 'expected at least one row'),
);
export type JsonRows = v.InferOutput<typeof RowsSchema>;

export function parseJsonRows(
	text: string,
): { ok: true; rows: JsonRows } | { ok: false; reason: string } {
	let parsed: unknown;
	try {
		parsed = JSON.parse(text);
	} catch (e) {
		return { ok: false, reason: e instanceof Error ? e.message : String(e) };
	}
	const result = v.safeParse(RowsSchema, parsed);
	return result.success
		? { ok: true, rows: result.output }
		: { ok: false, reason: result.issues[0].message };
}

const isWholeNumber = (value: unknown): value is number =>
	typeof value === 'number' && Number.isSafeInteger(value);

/** One column's vector: Int64 when every present value is a whole number, else inferred. */
function columnVector(values: unknown[]): Vector {
	const present = values.filter((value) => value !== null && value !== undefined);
	if (present.length > 0 && present.every(isWholeNumber)) {
		return vectorFromArray(
			values.map((value) => (isWholeNumber(value) ? BigInt(value) : null)),
			new Int64(),
		);
	}
	return vectorFromArray(values);
}

/** Every key of any row, in first-seen order. */
function columnNames(rows: JsonRows): string[] {
	const names = new Set<string>();
	for (const row of rows) for (const key of Object.keys(row)) names.add(key);
	return [...names];
}

/** A column per key; a row without the key gets null. */
export function rowsToTable(rows: JsonRows): Table {
	const columns: Record<string, Vector> = {};
	for (const name of columnNames(rows))
		columns[name] = columnVector(rows.map((row) => row[name] ?? null));
	return new Table(columns);
}

/** The Arrow IPC stream the catalog's create and insert doors take. */
export const rowsToArrow = (rows: JsonRows): Uint8Array => tableToIPC(rowsToTable(rows), 'stream');
