import * as v from 'valibot';

import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

// `action` and `object_type` are open strings, so an action the catalog adds still shows in the feed.
// `event_id`, `occurred_at` and `extra` are required although the model marks them optional: the catalog
// fills each with a default.

type EventWire = components['schemas']['CatalogControlEvent'];
type PageWire = components['schemas']['EventsResponse'];

export const ControlEventSchema = mirrors<
	EventWire,
	'event_id' | 'occurred_at' | 'action' | 'object_type' | 'extra'
>()(
	v.object({
		event_id: v.string(),
		occurred_at: v.string(), // ISO-8601 UTC
		action: v.string(),
		object_type: v.string(),
		object_id: v.string(),
		actor: v.optional(v.nullable(v.string()), null),
		extra: v.record(v.string(), v.unknown()),
		namespace_uuid: v.optional(v.nullable(v.string())),
		object_name: v.optional(v.nullable(v.string())),
		object_uuid: v.optional(v.nullable(v.string())),
	}),
);
export type ControlEvent = v.InferOutput<typeof ControlEventSchema>;

/** A page of events. Each event is parsed on its own (`readEvent`), so one that does not fit is shown as
 *  unreadable and does not stop the cursor. */
export const EventsEnvelopeSchema = mirrors<PageWire, 'events'>()(
	v.object({
		events: v.array(v.unknown()),
		cursor: v.number(),
		reset: v.boolean(),
	}),
);

export type FeedEntry =
	| { kind: 'event'; key: string; event: ControlEvent }
	| { kind: 'unreadable'; key: string; reason: string };

/** One wire event as a window entry; `fallbackKey` names an entry whose own id is unreadable. */
export function readEvent(raw: unknown, fallbackKey: string): FeedEntry {
	const parsed = v.safeParse(ControlEventSchema, raw);
	if (parsed.success) return { kind: 'event', key: parsed.output.event_id, event: parsed.output };
	const reason = parsed.issues.map((issue) => v.getDotPath(issue) ?? issue.message).join(', ');
	return {
		kind: 'unreadable',
		key: fallbackKey,
		reason: `does not match the contract (${reason})`,
	};
}

/** A grant event's `extra`; `condition` is set on a time-boxed grant. */
const GrantExtraSchema = v.object({
	relation: v.string(),
	subject: v.string(),
	condition: v.optional(v.nullable(v.string()), null),
});
type GrantDetail = v.InferOutput<typeof GrantExtraSchema>;

/** The grant an event announces, or `null` when it announces none. */
export function grantDetail(e: ControlEvent): GrantDetail | null {
	const parsed = v.safeParse(GrantExtraSchema, e.extra);
	return parsed.success ? parsed.output : null;
}

export const objectLabel = (e: ControlEvent): string => e.object_name ?? e.object_id;
