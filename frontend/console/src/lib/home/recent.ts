import type { Commit } from '#lib/api/commit-feed.ts';

/** How many tables Home lists as recently changed. */
export const RECENT_TABLES = 8;

/** The operations that end a table under its name: after one, no table stands there to be read. */
const ENDING = new Set(['drop_table', 'deregister_table']);

/** A table the newest commits changed, with the newest commit that changed it, and whether that change
 *  ended it under this name (a drop, a deregister, or a rename away), so that nothing more is asked of it. */
export interface RecentTable {
	table: string;
	commit: Commit;
	ended: boolean;
}

/** The tables the newest commits changed, newest first, each once with its newest change: at most `limit`
 *  of them. `commits` is the feed's page, newest first. A rename counts as a change of both names: the new
 *  one stands, the old one ended. */
export function recentTables(
	commits: readonly Commit[],
	limit: number = RECENT_TABLES,
): RecentTable[] {
	const seen = new Map<string, RecentTable>();
	const note = (table: string, commit: Commit, ended: boolean): void => {
		if (seen.size < limit && !seen.has(table)) seen.set(table, { table, commit, ended });
	};
	for (const commit of commits) {
		for (const table of commit.tables) note(table, commit, ENDING.has(commit.operation));
		if (commit.renamedFrom !== null) note(commit.renamedFrom, commit, true);
		if (seen.size >= limit) break;
	}
	return [...seen.values()];
}
