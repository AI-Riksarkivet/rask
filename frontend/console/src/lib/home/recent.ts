import type { Commit } from '#lib/api/commit-feed.ts';

const ENDING = new Set(['drop_table', 'deregister_table']);
/** Maintenance's clean-up, which changes no row and no column. */
const CLEAN_UP = 'expire_versions';

export interface RecentTable {
	table: string;
	/** Its newest change. */
	commit: Commit;
}

/** The tables that `commits`, newest first, changed, without those whose newest change dropped, deregistered or renamed
 *  them away. */
export function recentTables(commits: readonly Commit[]): RecentTable[] {
	const seen = new Set<string>();
	const recent: RecentTable[] = [];
	for (const commit of commits) {
		if (commit.operation === CLEAN_UP) continue;
		for (const table of commit.tables) {
			if (!seen.has(table) && !ENDING.has(commit.operation)) recent.push({ table, commit });
			seen.add(table);
		}
		if (commit.renamedFrom !== null) seen.add(commit.renamedFrom);
	}
	return recent;
}
