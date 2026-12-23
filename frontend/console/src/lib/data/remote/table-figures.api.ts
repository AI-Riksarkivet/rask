/**
 * A table's row count, size and last commit time, for a list row. The catalog answers these one table at a time,
 * so read them only for the rows on screen.
 */
import * as v from 'valibot';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

/** Tables read at once, across every list on the page. */
const FIGURES_IN_FLIGHT = 4;

/** Each is `null` where the table has none, as a declared one holds no data, and `undefined` where it could not be
 *  read. */
export type TableFigures = {
	rows: number | null | undefined;
	bytes: number | null | undefined;
	/** The newest version's commit time. */
	modified: string | null | undefined;
	/** The requests behind this that failed, for the data layer, which looks for one that got no answer. */
	failed: readonly ApiFailure[];
};

const StatsSchema = v.looseObject({
	num_rows: v.optional(v.nullable(v.number())),
	total_bytes: v.optional(v.nullable(v.number())),
});
const NewestSchema = v.looseObject({
	versions: v.array(v.looseObject({ timestamp: v.optional(v.nullable(v.string())) })),
});

let inFlight = 0;
const waiting: (() => void)[] = [];

async function seat<T>(run: () => Promise<T>): Promise<T> {
	if (inFlight >= FIGURES_IN_FLIGHT) await new Promise<void>((resolve) => waiting.push(resolve));
	inFlight += 1;
	try {
		return await run();
	} finally {
		inFlight -= 1;
		waiting.shift()?.();
	}
}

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
	seat(async () => {
		const [stats, newest] = await Promise.all([
			catalogJSON(`/v1/table/${enc(table)}/stats`, { method: 'POST' }).then((res) =>
				parsed(res, StatsSchema),
			),
			catalogJSON(`/management/v1/table/${enc(table)}/history?limit=1`).then((res) =>
				parsed(res, NewestSchema),
			),
		]);
		return {
			rows: figureOf(stats, (s) => s.num_rows),
			bytes: figureOf(stats, (s) => s.total_bytes),
			modified: figureOf(newest, (n) => n.versions[0]?.timestamp),
			failed: [stats, newest].flatMap((answer) => (answer.ok ? [] : [answer])),
		};
	}),
);
