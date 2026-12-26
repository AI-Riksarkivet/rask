import * as v from 'valibot';
import type { components } from './generated/catalog.ts';
import { mirrors } from './mirrors.ts';
import { parse } from './parse.js';

/**
 * The catalog's commit feed (`GET /management/v1/commit-events`, docs/COMMIT-EVENTS.md): one row read as a
 * commit, and the pulse the data panels re-read on. A row is a CloudEvents envelope with an OpenLineage
 * event as its `data`.
 */

/** One page of the feed. `reset` says the stream no longer holds what followed the cursor sent. */
export const CommitPageSchema = mirrors<components['schemas']['CommitEvents']>()(
	v.object({
		events: v.array(v.object({ seq: v.number(), event: v.record(v.string(), v.unknown()) })),
		cursor: v.number(),
		reset: v.boolean(),
	}),
);

export type CommitPage = v.InferOutput<typeof CommitPageSchema>;
export type CommitEntry = CommitPage['events'][number];

const FacetsSchema = v.looseObject({
	rask_lance: v.optional(
		v.looseObject({
			operation: v.optional(v.string()),
			version: v.optional(v.number()),
			ref: v.optional(v.string()),
			tableUuid: v.optional(v.string()),
		}),
	),
	rask_author: v.optional(v.looseObject({ sub: v.optional(v.string()) })),
	// A rename is a dataset change on the new name whose standard facet names the old one.
	lifecycleStateChange: v.optional(
		v.looseObject({
			lifecycleStateChange: v.optional(v.string()),
			previousIdentifier: v.optional(v.looseObject({ name: v.string() })),
		}),
	),
});

const DatasetSchema = v.looseObject({ name: v.string(), facets: v.optional(FacetsSchema) });

/** A run event, or a dataset change (a `DatasetEvent`), which names no run. */
const LineageEventSchema = v.looseObject({
	eventType: v.optional(v.string()),
	eventTime: v.optional(v.string()),
	run: v.optional(v.looseObject({ facets: v.optional(FacetsSchema) })),
	outputs: v.optional(v.array(DatasetSchema)),
	dataset: v.optional(DatasetSchema),
});

const EnvelopeSchema = v.looseObject({
	id: v.string(),
	type: v.string(),
	time: v.optional(v.string()),
	data: LineageEventSchema,
});

/** One commit as the console shows it. */
export interface Commit {
	/** The row's position on the stream. */
	seq: number;
	/** The envelope's id, the same on every delivery; null for a row that is no envelope. */
	id: string | null;
	/** When it happened, offset included. */
	at: string | null;
	/** Whether it tells of a run that failed, as a maintenance pass may. */
	failed: boolean;
	/** What the catalog did (`insert`, `create_table`), else the run's state, else `event`. */
	operation: string;
	/** The tables it wrote or changed. */
	tables: string[];
	/** The first table's uuid, which a rename keeps. */
	uuid: string | null;
	/** The version it made on `branch`; null for a change that makes none, such as a drop. */
	version: number | null;
	/** Null for main. */
	branch: string | null;
	/** The verified author. */
	author: string | null;
	/** A renamed table's old name. */
	renamedFrom: string | null;
}

/** Read one feed row as a commit. A row that does not parse is listed as an `event` naming nothing, so the
 *  reader sees that something is there. */
export function readCommit(entry: CommitEntry): Commit {
	const read = v.safeParse(EnvelopeSchema, entry.event);
	if (!read.success) {
		return {
			seq: entry.seq,
			id: null,
			at: null,
			failed: false,
			operation: 'event',
			tables: [],
			uuid: null,
			version: null,
			branch: null,
			author: null,
			renamedFrom: null,
		};
	}
	const { id, time, data } = read.output;
	const facets = data.run?.facets ?? data.dataset?.facets;
	const written = data.outputs?.[0] ?? data.dataset;
	return {
		seq: entry.seq,
		id,
		at: time ?? data.eventTime ?? null,
		failed: data.eventType === 'FAIL',
		operation: facets?.rask_lance?.operation ?? data.eventType ?? 'event',
		tables: data.outputs?.map((output) => output.name) ?? (data.dataset ? [data.dataset.name] : []),
		uuid: written?.facets?.rask_lance?.tableUuid ?? null,
		version: facets?.rask_lance?.version ?? null,
		branch: facets?.rask_lance?.ref ?? null,
		author: facets?.rask_author?.sub ?? null,
		renamedFrom:
			facets?.lifecycleStateChange?.lifecycleStateChange === 'RENAME'
				? (facets.lifecycleStateChange.previousIdentifier?.name ?? null)
				: null,
	};
}

export interface CommitPulse {
	/** A count of the changes seen, 0 at first. It is not the stream's sequence, because a reset can hand back
	 *  the cursor already held, and a reset is a change. */
	generation: number;
}

export const POLL_MS = 5000;
/** Short, so a hung upstream cannot stall the loop. */
export const PROBE_TIMEOUT_MS = 4000;
/** The most stream messages one follow reads. Messages the caller may not see count too, so a lower limit
 *  would fall behind for good on a busy estate. */
const FOLLOW_LIMIT = 100;
/** The most stream messages a list of recent commits reads, the door's ceiling. The reader is served only
 *  those of them they may see. */
export const RECENT_WINDOW = 500;

export interface CommitPulseOptions {
	/** The catalog's same-origin base, `/api/catalog`. */
	catalogApi: string;
	/** `authorizedFetch`, or a test's own. */
	fetch: (input: string, init?: RequestInit) => Promise<Response>;
	/** The wait between polls; a test passes its own. */
	sleep?: (ms: number) => Promise<void>;
}

/**
 * Follow the feed from the stream's head, and yield when a commit the caller may see arrives.
 *
 * After a visible commit the follower moves to the head, so a burst of commits is one pulse. The pulse is
 * yielded after the head is read, so no commit falls between the two. A `reset` page pulses too: what was
 * missed cannot be read, so every panel must re-read.
 *
 * A failed read neither throws nor ends the stream. Each panel shows its own read's failure, which a cursor
 * that threw would replace with an error boundary.
 */
export async function* commitPulse(opts: CommitPulseOptions): AsyncGenerator<CommitPulse> {
	const { catalogApi, fetch } = opts;
	const sleep =
		opts.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));

	/** One page of the feed, or `null` when the read failed. */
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
	/** `since=0` would read from the stream's oldest message, so a head answering 0 (an empty stream, or a
	 *  newest message that cannot be judged yet) is asked again. */
	const usable = (cursor: number): number | null => (cursor > 0 ? cursor : null);

	let since: number | null = null;
	let arrived = false;
	let generation = 0;
	for (;;) {
		if (since === null) {
			const answered = await head();
			if (answered !== null) {
				since = usable(answered);
				if (!arrived) {
					// The first answer is the cursor's arrival, which no consumer reads as a change.
					arrived = true;
					yield { generation };
				} else if (since !== null) {
					// The head moved off 0: commits landed that the follower has not read.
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
