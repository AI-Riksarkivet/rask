/**
 * The commits the Events panel lists. They live in this module because the dock mounts a panel anew when it is moved,
 * maximized or popped out, and a popped-out panel cannot read the page's context.
 */
import { RECENT_WINDOW, type Commit } from '#lib/api/commit-feed.ts';
import { readRecentCommits } from '#lib/data/remote/commits.api.ts';

export class EventFeed {
	/** Newest first. A failed read keeps the last ones. */
	commits = $state.raw<Commit[]>([]);
	/** True once the first read has answered or failed. */
	settled = $state(false);
	/** Why the last read failed. */
	failure = $state<string | null>(null);

	async poll(): Promise<void> {
		try {
			const res = await readRecentCommits(RECENT_WINDOW);
			if (res.ok) {
				this.commits = res.data;
				this.failure = null;
			} else {
				this.failure =
					res.status === 0
						? 'the catalog could not be reached'
						: `HTTP ${res.status}: ${res.detail}`;
			}
		} finally {
			this.settled = true;
		}
	}
}

export const eventFeed = new EventFeed();
