import { liveRead, type LiveCursor } from '#lib/api/live.svelte.ts';
import { commitFeed, controlFeed } from './feeds.api.ts';

/**
 * The console's live cursors. Pass one to `liveRead` uncalled, since `liveRead` opens it on mount:
 *
 *     liveRead(commitTick, () => load());
 */
export { liveRead, type LiveCursor };

/** Moves when a commit the caller may see lands. */
export function commitTick(): LiveCursor {
	const feed = commitFeed();
	return {
		get current() {
			return feed.current?.generation;
		},
		get connected() {
			return feed.connected;
		},
	};
}

/** Moves on a governance change (grants, warehouses, projects), and only for an estate admin. */
export function controlTick(): LiveCursor {
	const feed = controlFeed();
	return {
		get current() {
			return feed.current?.generation;
		},
		get connected() {
			return feed.connected;
		},
	};
}
