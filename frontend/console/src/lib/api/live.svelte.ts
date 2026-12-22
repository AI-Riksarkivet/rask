import { onMount, untrack } from 'svelte';

/** A number that moves when something changed; undefined until its stream's first value. */
export interface LiveCursor {
	readonly current: number | undefined;
	readonly connected: boolean;
}

/**
 * Call `read` once on mount, and again whenever the cursor advances or `key` changes.
 *
 * The first read does not wait for the cursor, so a page whose stream never connects still shows its data.
 * `key` (a route parameter, a selection) is passed to `read`, so a loader can drop an answer that a later
 * navigation superseded.
 *
 * The cursor is opened on mount and never at component init: a live query touched during render holds the
 * page's first paint until its first value, a round trip to the catalog.
 */
export function liveRead<K = void>(
	open: () => LiveCursor,
	read: (key: K) => unknown,
	key?: () => K,
): void {
	let cursor = $state<LiveCursor | null>(null);
	onMount(() => {
		cursor = open();
	});

	let started = false;
	let lastCursor: number | undefined;
	let lastKey: K | undefined;

	$effect(() => {
		const seq = cursor?.current;
		const current = key?.() as K;
		const keyChanged = current !== lastKey;
		const moved = cursorMoved(lastCursor, seq);
		lastKey = current;
		lastCursor = seq;

		if (!shouldRead({ started, keyChanged, cursorMoved: moved })) return;
		started = true;
		untrack(() => {
			void read(current);
		});
	});
}

export function shouldRead(state: {
	started: boolean;
	keyChanged: boolean;
	cursorMoved: boolean;
}): boolean {
	return !state.started || state.keyChanged || state.cursorMoved;
}

/** Whether the cursor moved. Its first arrival is no move, or every page load would read twice. */
export function cursorMoved(previous: number | undefined, next: number | undefined): boolean {
	return previous !== undefined && next !== previous;
}
