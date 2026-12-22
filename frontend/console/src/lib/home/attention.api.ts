/** What Home reads for its "needs attention" list. */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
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
