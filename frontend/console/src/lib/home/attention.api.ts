/** What Home reads for its "needs attention" list. */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

export const DUE_PAGE = 100;
export const REFUSED_PAGE = 50;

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

const RefusedSchema = v.looseObject({
	events: v.array(v.looseObject({ event_id: v.string(), refused_at: v.string() })),
	next: v.optional(v.nullable(v.number())),
});
export type RefusedAnswer = v.InferOutput<typeof RefusedSchema>;

/** The first page of the events the message bus refused; only an estate admin may read them. */
export const fetchRefusedEvents = query(async (): Promise<ApiResult<RefusedAnswer>> =>
	parsed(
		await catalogJSON(`/management/v1/events-owed/refused?limit=${REFUSED_PAGE}`),
		RefusedSchema,
	),
);
