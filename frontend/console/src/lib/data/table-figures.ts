/**
 * A table's row count, size and last commit time, for a list row. The catalog answers these one table at a time,
 * so read them only for the rows on screen.
 */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';

/** Tables read at once, across every list on the page. */
const FIGURES_IN_FLIGHT = 4;

/** `null` where the table has none: a declared table holds no data. */
export type TableFigures = {
	rows: number | null;
	bytes: number | null;
	/** The newest version's commit time. */
	modified: string | null;
	/** The commit log could not be read, so `modified` is unknown. */
	modifiedUnread: boolean;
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

/** One table's figures. A 404 means a declared table with no data; any other failure of the stats read is
 *  returned. */
export function readTableFigures(table: string): Promise<ApiResult<TableFigures>> {
	return seat(async () => {
		const [stats, newest] = await Promise.all([
			catalogJSON(`/v1/table/${enc(table)}/stats`, { method: 'POST' }).then((res) =>
				parsed(res, StatsSchema),
			),
			catalogJSON(`/management/v1/table/${enc(table)}/history?limit=1`).then((res) =>
				parsed(res, NewestSchema),
			),
		]);
		if (!stats.ok && stats.status !== 404) return stats;
		return {
			ok: true,
			data: {
				rows: stats.ok ? (stats.data.num_rows ?? null) : null,
				bytes: stats.ok ? (stats.data.total_bytes ?? null) : null,
				modified: newest.ok ? (newest.data.versions[0]?.timestamp ?? null) : null,
				modifiedUnread: !newest.ok && newest.status !== 404,
			},
		};
	});
}
