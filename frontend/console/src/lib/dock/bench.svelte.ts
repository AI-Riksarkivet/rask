/**
 * The workbench's shared commit feed — ONE `EventFeed` for the page, held in this module.
 *
 * A module and not the panel, because the dock renders only the active tab of a group and remounts
 * a panel when it is moved, maximized or popped out: anything a panel must show again after that
 * lives here. Not in context either: a popped-out panel is mounted in another window, outside the
 * page's component tree, and reads this same instance.
 */
import { RECENT_WINDOW, type Commit } from '#lib/api/commit-feed.ts';
import { readRecentCommits } from '#lib/data/remote/commits.api.ts';

/** The catalog's commit feed, newest first, as the Events panel lists it. */
export class EventFeed {
	commits = $state.raw<Commit[]>([]);
	/** True once the FIRST read settled (success or failure) — before that the panel says
	 * "connecting", never "no events". */
	settled = $state(false);
	/** Why the last read failed, in words, or null once one answered: the panel says so rather than
	 *  "nothing you may see", which only an answered read can say. */
	failure = $state<string | null>(null);

	async poll(): Promise<void> {
		try {
			const res = await readRecentCommits(RECENT_WINDOW);
			// A failed read PRESERVES the last good rows.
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
