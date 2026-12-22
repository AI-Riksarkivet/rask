import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { CommitPageSchema, readCommit, type Commit } from '#lib/api/commit-feed.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

/** Asks in all for a page the catalog answers 429. */
export const SEATED_ATTEMPTS = 3;
const LONGEST_WAIT_SECONDS = 5;

const pause = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * The newest commits the caller may see, newest first. `window` is how many messages of the stream are read, so
 * the answer is shorter for a caller who may not see them all, and it names at most 50 tables
 * (`docs/COMMIT-EVENTS.md`).
 *
 * A catalog replica serves a few pages at once and answers the next 429, which is asked again after the wait
 * that `Retry-After` names.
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

/** {@link readRecentCommits} as a shared read. */
export const fetchRecentCommits = query(v.number(), (window: number) => readRecentCommits(window));
