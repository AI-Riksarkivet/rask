import * as v from 'valibot';
import type { components } from './generated/catalog.ts';
import { mirrors } from './mirrors.ts';
import { parse } from './parse.js';

/**
 * The catalog's commit feed (`GET /management/v1/commit-events`, docs/COMMIT-EVENTS.md): how the console
 * reads one announcement, and the pulse every data-shaped panel re-reads on.
 *
 * A feed row is the CloudEvents envelope the catalog published, its OpenLineage event as `data`, served
 * whole: what a person reads off a commit (its time, what it did, the tables it wrote, who wrote it) is
 * read from that event here, in one place.
 */

/** One page of the feed, parsed at the wire boundary: the rows, the cursor to pass back, and whether
 *  the stream no longer holds what followed the cursor sent. */
export const CommitPageSchema = mirrors<components['schemas']['CommitEvents']>()(
	v.object({
		events: v.array(v.object({ seq: v.number(), event: v.record(v.string(), v.unknown()) })),
		cursor: v.number(),
		reset: v.boolean(),
	}),
);

export type CommitPage = v.InferOutput<typeof CommitPageSchema>;
export type CommitEntry = CommitPage['events'][number];

/** A facet bag: rask's own two facets, each read for the one field the console shows, and the
 *  standard lifecycle facet a rename carries. */
const FacetsSchema = v.looseObject({
	rask_lance: v.optional(v.looseObject({ operation: v.optional(v.string()) })),
	rask_author: v.optional(v.looseObject({ sub: v.optional(v.string()) })),
	// A rename is a dataset change on the new name whose standard facet names the old one.
	lifecycleStateChange: v.optional(
		v.looseObject({
			lifecycleStateChange: v.optional(v.string()),
			previousIdentifier: v.optional(v.looseObject({ name: v.string() })),
		}),
	),
});

/** A dataset as an OpenLineage event names it. */
const DatasetSchema = v.looseObject({ name: v.string(), facets: v.optional(FacetsSchema) });

/** The OpenLineage event an envelope carries: a run event, or a dataset change (a `DatasetEvent`,
 *  which names no run and no job). Only what the console reads is named. */
const LineageEventSchema = v.looseObject({
	eventType: v.optional(v.string()),
	eventTime: v.optional(v.string()),
	run: v.optional(v.looseObject({ facets: v.optional(FacetsSchema) })),
	job: v.optional(v.looseObject({ namespace: v.string(), name: v.string() })),
	outputs: v.optional(v.array(DatasetSchema)),
	dataset: v.optional(DatasetSchema),
});

/** The CloudEvents envelope a row carries (docs/COMMIT-EVENTS.md § The envelope on the bus). */
const EnvelopeSchema = v.looseObject({
	id: v.string(),
	type: v.string(),
	time: v.optional(v.string()),
	data: LineageEventSchema,
});

/** One commit as the console shows it. */
export interface Commit {
	/** The row's position on the commit topic's stream. */
	seq: number;
	/** The envelope's id, which names one event however often it is delivered; null for a row that
	 *  does not read as an envelope. */
	id: string | null;
	/** When it happened, offset included; null when the event names no instant. */
	at: string | null;
	/** The run's state (`COMPLETE`, `FAIL`, ...); null for a dataset change, which ends no run. */
	state: string | null;
	/** The job that ran, `<namespace>/<name>`; null for a dataset change. */
	job: string | null;
	/** What the catalog did (`insert`, `create_table`, `rename_table`, ...): the `rask_lance` facet's
	 *  `operation`, else the run's state, else `event`. */
	operation: string;
	/** The tables it wrote: a run's outputs, or the table a dataset change changed. */
	tables: string[];
	/** The verified author, the `rask_author` facet's `sub`; null when it names none. */
	author: string | null;
	/** The name a rename moved the table away from, its `lifecycleStateChange` facet's `previousIdentifier`;
	 *  null for any other change. */
	renamedFrom: string | null;
}

/**
 * Read one feed row as a commit. A row whose envelope does not read as one carrying an OpenLineage
 * event is still listed, by its position, as an `event` naming nothing: the catalog serves only
 * announcements it parsed, so such a row is contract drift the reader is shown rather than hidden.
 */
export function readCommit(entry: CommitEntry): Commit {
	const read = v.safeParse(EnvelopeSchema, entry.event);
	if (!read.success) {
		return {
			seq: entry.seq,
			id: null,
			at: null,
			state: null,
			job: null,
			operation: 'event',
			tables: [],
			author: null,
			renamedFrom: null,
		};
	}
	const { id, time, data } = read.output;
	const facets = data.run?.facets ?? data.dataset?.facets;
	const state = data.dataset && !data.run ? null : (data.eventType ?? null);
	return {
		seq: entry.seq,
		id,
		at: time ?? data.eventTime ?? null,
		state,
		job: data.job ? `${data.job.namespace}/${data.job.name}` : null,
		operation: facets?.rask_lance?.operation ?? state ?? 'event',
		tables: data.outputs?.map((output) => output.name) ?? (data.dataset ? [data.dataset.name] : []),
		author: facets?.rask_author?.sub ?? null,
		renamedFrom:
			facets?.lifecycleStateChange?.lifecycleStateChange === 'RENAME'
				? (facets.lifecycleStateChange.previousIdentifier?.name ?? null)
				: null,
	};
}

/** One beat of the commit feed: a number that moves when a commit this caller may see arrived. */
export interface CommitPulse {
	/** A count of the changes seen since the pulse opened, 0 at its arrival: the cursor every
	 *  data-shaped surface re-reads on. A count of our own, not the stream's sequence, because a reset can
	 *  hand back the very cursor the follower held, and a reset is a change every panel must re-read on. */
	generation: number;
}

/** How often the feed is followed. */
export const POLL_MS = 5000;
/** A probe is a liveness signal, not a page load: bound it so a wedged upstream can't stall the loop. */
export const PROBE_TIMEOUT_MS = 4000;
/**
 * The most stream messages one follow reads. A read moves the cursor past every message it read, served
 * or not, so a follower reading fewer messages a poll than the estate commits would fall behind for
 * good on an estate where most commits are someone else's. The door's own default.
 */
export const FOLLOW_LIMIT = 100;
/**
 * The most stream messages a list of recent commits reads: the door's own ceiling. A reader is served
 * only the commits they may see among them, so a list says how many it looked at when none was one.
 */
export const RECENT_WINDOW = 500;

export interface CommitPulseOptions {
	/** The catalog's same-origin base, `/api/catalog`. */
	catalogApi: string;
	/** The fetch to use — `authorizedFetch`, so the signed-in person's bearer rides along. */
	fetch: (input: string, init?: RequestInit) => Promise<Response>;
	/** The wait between polls; a test passes its own. */
	sleep?: (ms: number) => Promise<void>;
}

/**
 * The commit pulse: one stream carrying the cursor, opened once per page.
 *
 * FOLLOWED FORWARD from the stream's head. The head is a read with no `since` and a limit of one, whose
 * cursor is the newest message the stream holds; each poll then reads only what lies after the cursor,
 * and a poll at the head is one request of the stream. The feed judges every row per caller, so a
 * commit this caller may not see moves the cursor and pulses nothing.
 *
 * ONE PULSE PER BURST. When a visible commit arrives the follower asks for the head again and stands
 * there, so a burst of commits is one pulse, not one every poll until it is drained: each pulse makes
 * every panel re-read, and that read sees the whole burst. The pulse is yielded after the head is
 * read, so no commit can fall between the two.
 *
 * NEVER `since=0`. That reads from the oldest message the stream holds. A head answering cursor 0 (an
 * empty stream, or a newest message whose signers' keys cannot be read yet) is asked again on the next
 * poll, and pulses nothing until it moves off 0.
 *
 * A RESET IS A CHANGE. A page answering `reset` says the stream no longer holds what followed the
 * cursor (retention removed it, or the stream was made again): what was missed cannot be read, so the
 * follower starts again from the head and pulses, and every panel re-reads.
 *
 * FAIL QUIET. A read that 401s, 403s, times out or cannot connect does NOT throw and does not end the
 * stream — it simply does not tick. Every consuming panel already renders its own honest sign-in /
 * denied / offline state from its own read's status; a cursor that threw would replace that with a
 * boundary error.
 */
export async function* commitPulse(opts: CommitPulseOptions): AsyncGenerator<CommitPulse> {
	const { catalogApi, fetch } = opts;
	const sleep =
		opts.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));

	/** One page of the feed, or `null` when the read did not resolve. */
	async function read(query: string): Promise<CommitPage | null> {
		try {
			const res = await fetch(`${catalogApi}/management/v1/commit-events?${query}`, {
				signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
			});
			if (!res.ok) return null;
			return parse(CommitPageSchema, await res.json());
		} catch {
			return null;
		}
	}
	const head = async (): Promise<number | null> => (await read('limit=1'))?.cursor ?? null;
	/** A cursor to follow from, or `null` for none: `since=0` reads from the oldest message the stream
	 *  holds, so a head answering 0 (an empty stream, or one whose newest message cannot be judged yet)
	 *  is no place to follow from, and the head is asked again instead. */
	const usable = (cursor: number): number | null => (cursor > 0 ? cursor : null);

	// Where the follower stands; `null` until the head names a place to follow from.
	let since: number | null = null;
	let arrived = false;
	let generation = 0;
	for (;;) {
		if (since === null) {
			const answered = await head();
			if (answered !== null) {
				since = usable(answered);
				if (!arrived) {
					// The first answer is the cursor's ARRIVAL: it settles every consumer into an honest
					// state instead of leaving it in `pending`.
					arrived = true;
					yield { generation };
				} else if (since !== null) {
					// The head moved off 0 while the follower waited: commits landed it has not judged.
					generation += 1;
					yield { generation };
				}
			}
		} else {
			const page = await read(`since=${since}&limit=${FOLLOW_LIMIT}`);
			if (page !== null) {
				since = usable(page.cursor);
				if (page.reset || page.events.length > 0) {
					const answered = await head();
					since = answered === null ? since : usable(answered);
					generation += 1;
					yield { generation };
				}
			}
		}
		await sleep(POLL_MS);
	}
}
