import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { CommitPageSchema, readCommit, type Commit } from '#lib/api/commit-feed.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

/** How many times a page refused because the replica's feed seats were taken (429) is asked in all,
 *  and the longest wait between two asks, whatever `Retry-After` says. */
export const SEATED_ATTEMPTS = 3;
const LONGEST_WAIT_SECONDS = 5;

const pause = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * The newest commits the catalog's commit feed shows the caller, newest first: the feed's page with no
 * `since`, which reads the newest `window` messages of the commit topic's stream and serves those the
 * caller may see (each judged per table at the catalog, docs/COMMIT-EVENTS.md § What you can see), the
 * newest of them naming at most 50 distinct tables (§ The call, `limit`). So a reader holding little
 * sees fewer than `window`, and two readers see two different lists.
 *
 * A catalog replica serves a few pages at once and refuses the next 429 with `Retry-After`: such a
 * page is asked again after the wait it names (at most {@link LONGEST_WAIT_SECONDS} s), up to
 * {@link SEATED_ATTEMPTS} asks, and only then answered as the failure it is, never as an empty list.
 */
export async function readRecentCommits(
	window: number,
	sleep: (ms: number) => Promise<void> = pause,
): Promise<ApiResult<Commit[]>> {
	for (let attempt = 1; ; attempt += 1) {
		const page = parsed(
			await catalogJSON(`/management/v1/commit-events?limit=${window}`),
			CommitPageSchema,
		);
		if (page.ok) return { ok: true, data: page.data.events.map(readCommit).toReversed() };
		if (page.status !== 429 || attempt >= SEATED_ATTEMPTS) return page;
		await sleep(Math.min(page.retryAfterSeconds ?? 1, LONGEST_WAIT_SECONDS) * 1000);
	}
}

/** {@link readRecentCommits} as a shared read: a project's recent commits, on its Overview and its Activity. */
export const fetchRecentCommits = query(v.number(), (window: number) => readRecentCommits(window));
