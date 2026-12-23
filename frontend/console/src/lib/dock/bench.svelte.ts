/**
 * What the panels share. It lives in this module and in the address because the dock mounts a panel anew when it is
 * moved, maximized or popped out, and a popped-out panel cannot read the page's context.
 */
import { goto } from '$app/navigation';
import { page } from '$app/state';
import { workbenchHref, type Scope } from '#lib/scope.ts';
import { RECENT_WINDOW, type Commit } from '#lib/api/commit-feed.ts';
import { readRecentCommits } from '#lib/data/remote/commits.api.ts';
import { failedInWords } from '#lib/failed-in-words.ts';

/** The table whose rows, versions and lineage the panels show; null while none is chosen. */
export function tableOnBench(): string | null {
	return page.url.searchParams.get('table') || null;
}

/** Where a table that a panel names leads: onto the bench, which has the way to its page. */
export const benchHref = (_scope: Scope, table: string, query?: string): string =>
	workbenchHref(table, query);

/** Puts a table on the bench, and with it leaves the version chosen of the one before. */
export function putOnBench(table: string, { replace = false } = {}): void {
	// eslint-disable-next-line svelte/no-navigation-without-resolve -- `workbenchHref` resolves it
	void goto(workbenchHref(table), { replace });
}

/** Leaves the chosen version, so that the panels show the newest. */
export function showNewest(): void {
	const url = new URL(page.url.href);
	url.searchParams.delete('version');
	url.searchParams.delete('branch');
	void goto(url, { replace: true, reset: false });
}

/** The commits the Events panel lists. */
class EventFeed {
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
				this.failure = failedInWords(res);
			}
		} finally {
			this.settled = true;
		}
	}
}

export const eventFeed = new EventFeed();
