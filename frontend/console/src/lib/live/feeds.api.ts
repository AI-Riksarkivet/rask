import * as v from 'valibot';
import { catalogJSON } from '#lib/doors.ts';
import { authorizedFetch } from '#lib/api/client.ts';
import { commitPulse, POLL_MS, PROBE_TIMEOUT_MS, type CommitPulse } from '#lib/api/commit-feed.ts';
import { query } from '#lib/reads.svelte.ts';
import { page } from '$app/state';
import { isEstateAdmin } from '#lib/estate-admin.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import { EventsEnvelopeSchema, readEvent, type FeedEntry } from '#lib/admin/control.ts';

/**
 * The two feeds that say when the estate changed, each polled once per page however many surfaces read it.
 * `commitFeed` moves on a commit to a table the caller may see; `controlFeed` on a governance change
 * (warehouses, projects, grants), which never moves the commit feed.
 */

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** How many of the newest control events are kept: the 512 of a first answer, and what arrives after it. */
const WINDOW = 1_000;

export interface ControlFeed {
	/** Moves on every change. */
	generation: number;
	/** Newest first. */
	entries: readonly FeedEntry[];
	/** The last poll's failure, or null once one answered; `status` as in `ApiFailure`. */
	failure: { status: number; detail: string } | null;
}

/**
 * The catalog's governance events. Only an estate admin may read them.
 *
 * `generation` is a count of our own: a `reset` (the stream no longer holds what followed the cursor) is a
 * change, and it can hand back the same cursor. After a failed poll the next is still made, except after a
 * 403, which ends the feed.
 */
export const controlFeed = query.live(async function* (): AsyncGenerator<ControlFeed> {
	let cursor = 0;
	let generation = 0;
	let settled = false;
	let failure: ControlFeed['failure'] = null;
	const recent: FeedEntry[] = [];
	const seen = new Set<string>();
	const snapshot = (): ControlFeed => ({ generation, entries: recent.toReversed(), failure });
	for (;;) {
		// Asked on every tick: `me` can arrive or change after the feed opened.
		if (!isEstateAdmin(page.data.me)) {
			await sleep(POLL_MS);
			continue;
		}
		const res = await catalogJSON(`/management/v1/events?since=${cursor}`, {
			signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
		});
		const envelope = res.ok ? v.safeParse(EventsEnvelopeSchema, res.data) : null;
		if (!res.ok || !envelope?.success) {
			const next = res.ok
				? { status: 502, detail: 'catalog contract drift: the events page' }
				: { status: res.status, detail: res.detail };
			const repeated = failure?.status === next.status && failure.detail === next.detail;
			failure = next;
			if (!repeated) yield snapshot();
			if (next.status === 403) return;
			await sleep(POLL_MS);
			continue;
		}
		const probe = envelope.output;
		let changed = probe.reset || probe.cursor !== cursor || failure !== null;
		failure = null;
		if (probe.reset) {
			recent.length = 0;
			seen.clear();
		}
		probe.events.forEach((raw, index) => {
			const entry = readEvent(raw, `unreadable:${probe.cursor}:${index}`);
			if (seen.has(entry.key)) return;
			seen.add(entry.key);
			recent.push(entry);
			changed = true;
		});
		cursor = probe.cursor;
		for (const dropped of recent.splice(0, Math.max(recent.length - WINDOW, 0)))
			seen.delete(dropped.key);
		// The first answer is the cursor's arrival, which is no change.
		if (settled && changed) generation++;
		if (!settled || changed) {
			settled = true;
			yield snapshot();
		}
		await sleep(POLL_MS);
	}
});

/** The commits the caller may see, as a pulse. */
export const commitFeed = query.live(function (): AsyncGenerator<CommitPulse> {
	return commitPulse({ catalogApi: CATALOG_API, fetch: authorizedFetch });
});
