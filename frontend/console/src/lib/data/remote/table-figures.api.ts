/**
 * A table's row count, size and last commit time, for a list row. The catalog answers these one table at a time,
 * so read them only for the rows on screen.
 */
import * as v from 'valibot';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';
import { Turns } from '#lib/turns.ts';
import { TableSizeSchema, type TableSize } from '../catalog.ts';

/** The tables read at once, across every list on the page. */
const turns = new Turns(4);

/** Each is `null` where the table has none, as a declared one holds no data, and `undefined` where it could not be
 *  read. */
export type TableFigures = {
	rows: number | null | undefined;
	size: TableSize | null | undefined;
	/** The newest version's commit time. */
	modified: string | null | undefined;
	/** The requests behind this that failed, for the data layer, which looks for one that got no answer. */
	failed: readonly ApiFailure[];
};

const NewestSchema = v.looseObject({
	versions: v.array(
		v.looseObject({
			rows: v.optional(v.nullable(v.number())),
			timestamp: v.optional(v.nullable(v.string())),
		}),
	),
});

const enc = encodeURIComponent;

/** A 404 is a declared table, which holds no data. */
function figureOf<T, F>(
	answer: ApiResult<T>,
	pick: (data: T) => F | null | undefined,
): F | null | undefined {
	if (answer.ok) return pick(answer.data) ?? null;
	return answer.status === 404 ? null : undefined;
}

export const fetchTableFigures = query(v.string(), (table): Promise<TableFigures> =>
	turns.take(async () => {
		const [size, newest] = await Promise.all([
			catalogJSON(`/management/v1/table/${enc(table)}/size`).then((res) =>
				parsed(res, TableSizeSchema),
			),
			catalogJSON(`/management/v1/table/${enc(table)}/history?limit=1`).then((res) =>
				parsed(res, NewestSchema),
			),
		]);
		return {
			rows: figureOf(newest, (n) => n.versions[0]?.rows),
			size: figureOf(size, (s) => s),
			modified: figureOf(newest, (n) => n.versions[0]?.timestamp),
			failed: [size, newest].flatMap((answer) => (answer.ok ? [] : [answer])),
		};
	}),
);
