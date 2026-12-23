/** What Home reads. */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { readLastPass, type LastPass } from '#lib/data/remote/table-health.api.ts';
import { catalogListing, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

export const DUE_PAGE = 100;

const DueSchema = v.looseObject({
	tables: v.array(v.looseObject({ table: v.string(), evaluated_at: v.string() })),
	page_token: v.optional(v.nullable(v.string())),
});
export type DueAnswer = v.InferOutput<typeof DueSchema>;

/**
 * The tables due for maintenance on which the reader holds `can_maintain`, read until `DUE_PAGE` are found;
 * a `page_token` says there are more.
 */
export const fetchMaintenanceDue = query(async (): Promise<ApiResult<DueAnswer>> =>
	parsed(
		await catalogListing(`/management/v1/maintenance/due?limit=${DUE_PAGE}`, 'tables', {
			enough: DUE_PAGE,
		}),
		DueSchema,
	),
);

const RECENT_TABLES = 8;
/** Each is a request of its own, and the commits an estate admin reads name tables that they may not see. */
const MOST_ASKED = 50;

/** The first of `tables` that the catalog still shows the reader, each with its last maintenance. One that answers 404 is
 *  gone, or not theirs to see. */
export const fetchStanding = query('unchecked', async (tables: readonly string[]) => {
	const left = tables.slice(0, MOST_ASKED);
	const standing: [string, ApiResult<LastPass | null>][] = [];
	while (left.length > 0 && standing.length < RECENT_TABLES) {
		const asked = left.splice(0, RECENT_TABLES - standing.length);
		const passes = await Promise.all(asked.map((table) => readLastPass(table)));
		for (const [i, table] of asked.entries()) {
			const pass = passes[i];
			if (pass && (pass.ok || pass.status !== 404)) standing.push([table, pass]);
		}
	}
	return Object.fromEntries(standing);
});
