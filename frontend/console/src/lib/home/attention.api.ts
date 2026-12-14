/**
 * What Home reads for its "needs attention" summary, each from a door the catalog already serves and
 * each judged there for the signed-in reader: the tables a compaction or an index optimize is due on
 * (`GET /management/v1/maintenance/due`, listed to a caller holding `can_maintain` on each), a table's
 * last maintenance pass (`GET /management/v1/table/{id}/tasks`), and the events the bus refused
 * (`GET /management/v1/events-owed/refused`, an estate admin's). A warehouse's trash is
 * `fetchWarehouseTrash`, shared with the warehouse page.
 */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

/** How many due tables Home asks for: it shows a count and the first few, never the whole list. */
export const DUE_PAGE = 100;
/** How many refused events Home asks for. */
export const REFUSED_PAGE = 50;

const DueSchema = v.looseObject({
	tables: v.array(v.looseObject({ table: v.string(), evaluated_at: v.string() })),
	page_token: v.optional(v.nullable(v.string())),
});
export type DueAnswer = v.InferOutput<typeof DueSchema>;

/** The first page of the tables maintenance is due on that the reader may maintain. */
export const fetchMaintenanceDue = query(async (): Promise<ApiResult<DueAnswer>> =>
	parsed(await catalogJSON(`/management/v1/maintenance/due?limit=${DUE_PAGE}`), DueSchema),
);

const RefusedSchema = v.looseObject({
	events: v.array(v.looseObject({ event_id: v.string(), refused_at: v.string() })),
	next: v.optional(v.nullable(v.number())),
});
export type RefusedAnswer = v.InferOutput<typeof RefusedSchema>;

/** The first page of the events the bus refused. */
export const fetchRefusedEvents = query(async (): Promise<ApiResult<RefusedAnswer>> =>
	parsed(
		await catalogJSON(`/management/v1/events-owed/refused?limit=${REFUSED_PAGE}`),
		RefusedSchema,
	),
);
