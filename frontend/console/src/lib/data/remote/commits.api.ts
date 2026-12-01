import * as v from 'valibot';
import type { ApiResult } from '#lib/api/client.ts';
import { CommitPageSchema, readCommit, type Commit } from '#lib/api/commit-feed.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { query } from '#lib/reads.svelte.ts';

/**
 * The newest commits the catalog's commit feed shows the caller, newest first: the feed's page with no
 * `since`, which reads the newest `window` messages of the commit topic's stream and serves those the
 * caller may see (each judged per table at the catalog, docs/COMMIT-EVENTS.md § What you can see). So
 * a reader holding little sees fewer than `window`, and two readers see two different lists.
 */
export async function readRecentCommits(window: number): Promise<ApiResult<Commit[]>> {
	const page = parsed(
		await catalogJSON(`/management/v1/commit-events?limit=${window}`),
		CommitPageSchema,
	);
	return page.ok ? { ok: true, data: page.data.events.map(readCommit).toReversed() } : page;
}

/** {@link readRecentCommits} as a shared read: Home's recent commits. */
export const fetchRecentCommits = query(v.number(), readRecentCommits);
