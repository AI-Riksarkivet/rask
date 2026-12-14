/**
 * A table's figures for a list row: how many rows it holds and how many bytes (the spec's
 * `POST /v1/table/{id}/stats`), and when its newest version was committed (the newest entry of its
 * commit log, `GET /management/v1/table/{id}/history?limit=1`). Each is the describer's
 * (`can_get_metadata`), as the list itself is.
 *
 * No door answers these for many tables at once, so a list reads them for the rows it shows, never
 * for the whole list: every read of a figure goes through one queue that holds at most
 * {@link FIGURES_IN_FLIGHT} tables' reads at a time, however many rows ask.
 */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';

/** How many tables' figures are read at once, across every list on the page. */
const FIGURES_IN_FLIGHT = 4;

/** A table's figures; each `null` where the catalog has none to give (a declared table holds no data). */
export type TableFigures = {
	rows: number | null;
	bytes: number | null;
	/** The newest version's commit time, as the catalog serves it. */
	modified: string | null;
	/** The commit log could not be read (anything but "none to give"), so `modified` is not known. */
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

/** The figures of one table. A 404 from either read is "none to give" (a declared table has no
 *  dataset to count or log); any other failure of the stats read is the answer. */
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
