import type { Commit } from '#lib/api/commit-feed.ts';

export const RECENT_TABLES = 8;

const ENDING = new Set(['drop_table', 'deregister_table']);

export interface RecentTable {
	table: string;
	/** Its newest change. */
	commit: Commit;
	/** True when that change dropped, deregistered or renamed it, so that the name is no longer a table. */
	ended: boolean;
}

/** The tables that `commits`, newest first, changed. A rename counts for both names. */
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
