import type { ApiResult } from '#lib/api/client.ts';
import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
import type { LastPass } from '#lib/data/remote/table-health.api.ts';
import { fetchStanding } from './home.api.ts';
import { recentTables, type RecentTable } from './recent.ts';

type RecentPass = RecentTable & { pass: ApiResult<LastPass | null> };

/** The tables that the newest commits changed and that the reader still sees, with each one's last maintenance. Make it
 *  while a component starts. */
export class RecentTablesRead {
	readonly #commits = fetchRecentCommits(RECENT_WINDOW);
	readonly commits = $derived(this.#commits.current);
	readonly #recent = $derived(this.commits?.ok ? recentTables(this.commits.data) : null);
	readonly #standing = $derived(
		this.#recent === null ? null : fetchStanding(this.#recent.map(({ table }) => table)),
	);
	/** `null` until the catalog has said which of them the reader still sees. */
	readonly passes = $derived.by((): RecentPass[] | null => {
		const standing = this.#standing?.current;
		if (this.#recent === null || standing === undefined) return null;
		return this.#recent.flatMap((recent) => {
			const pass = standing[recent.table];
			return pass === undefined ? [] : [{ ...recent, pass }];
		});
	});

	retry(): void {
		void this.#commits.refresh();
	}
}
