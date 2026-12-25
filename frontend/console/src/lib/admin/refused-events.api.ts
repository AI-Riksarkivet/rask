/** The events the message bus refused, which the catalog keeps until someone asks for them again. */
import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { command, query } from '#lib/reads.svelte.ts';

type Wire = components['schemas'];

export const REFUSED_PAGE = 50;

const RefusedPageSchema = mirrors<Wire['RefusedEventsPage']>()(
	v.object({
		events: v.array(
			v.object({
				event_id: v.string(),
				/** Absent, like `subject`, where the event's body cannot be read. */
				type: v.optional(v.nullable(v.string())),
				subject: v.optional(v.nullable(v.string())),
				refusal: v.string(),
				owed_at: v.string(),
				refused_at: v.string(),
			}),
		),
		/** The `after` of the next page. */
		next: v.optional(v.nullable(v.number())),
	}),
);
type RefusedPage = v.InferOutput<typeof RefusedPageSchema>;
export type RefusedEvent = RefusedPage['events'][number];

/** One page, oldest first. Only an estate admin may read it. */
export const fetchRefusedEvents = query(
	v.object({ after: v.optional(v.number()) }),
	async ({ after }): Promise<ApiResult<RefusedPage>> => {
		const from = after === undefined ? '' : `&after=${after}`;
		return parsed(
			await catalogJSON(`/management/v1/events-owed/refused?limit=${REFUSED_PAGE}${from}`),
			RefusedPageSchema,
		);
	},
);

/** One refused event, and what it tells of, in words. */
type Named = { eventId: string; name: string };

const RetriedSchema = mirrors<Wire['RetriedEvent']>()(v.object({ event_id: v.string() }));

/** Asks the catalog to send the event again, which it does after it answers. An event refused again is back on the
 *  list. */
export const sendRefusedEventAgain = command(
	({ eventId, name }: Named) => `Send the refused event again: ${name} (${eventId})`,
	'unchecked',
	async ({ eventId }: Named) => {
		const result = parsed(
			await catalogJSON(`/management/v1/events-owed/${encodeURIComponent(eventId)}/retry`, {
				method: 'POST',
			}),
			RetriedSchema,
		);
		// Also after a refusal: a 404 means the list shown is out of date.
		fetchRefusedEvents.refreshEveryRead();
		return result;
	},
);

const EndedSchema = mirrors<Wire['EndedEvent']>()(v.object({ event_id: v.string() }));

/** Deletes the event, which is then never sent. */
export const removeRefusedEvent = command(
	({ eventId, name }: Named) => `Remove the refused event: ${name} (${eventId})`,
	'unchecked',
	async ({ eventId }: Named) => {
		const result = parsed(
			await catalogJSON(`/management/v1/events-owed/${encodeURIComponent(eventId)}`, {
				method: 'DELETE',
			}),
			EndedSchema,
		);
		fetchRefusedEvents.refreshEveryRead();
		return result;
	},
);
