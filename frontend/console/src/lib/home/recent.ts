import type { Commit } from '#lib/api/commit-feed.ts';

/** How many tables Home lists as recently changed. */
export const RECENT_TABLES = 8;

/** The tables the newest commits wrote, newest first, each once with the newest commit that wrote it:
 *  at most `limit` of them. `commits` is the feed's page, newest first. */
export function recentTables(
	commits: readonly Commit[],
	limit: number = RECENT_TABLES,
): { table: string; commit: Commit }[] {
	const seen = new Map<string, Commit>();
	for (const commit of commits) {
		for (const table of commit.tables) {
			if (seen.size >= limit) break;
			if (!seen.has(table)) seen.set(table, commit);
		}
		if (seen.size >= limit) break;
	}
	return [...seen.entries()].map(([table, commit]) => ({ table, commit }));
}
