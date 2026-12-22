/** The workbench page's setup: it restores the stored layout and views, and follows what another tab stores. */
import type { LayoutConfig } from 'horizon-layout';
import { LayoutAutosave } from './autosave.ts';
import type { LayoutRead } from './layout.ts';
import { viewsOf, type WorkbenchStore } from './store.ts';
import { DockViews } from './views.svelte.ts';

export interface WorkbenchSession {
	readonly store: WorkbenchStore;
	readonly autosave: LayoutAutosave;
	readonly views: DockViews;
	/** The stored layout when the page opened. */
	readonly restored: LayoutRead;
	/** Stops listening and writes a pending save. */
	stop(): void;
}

export interface SessionHooks {
	/** The layout on screen. */
	snapshot: () => LayoutConfig | null;
	/** Called when the stored layout changed after the page read it. `wasRefused` is true when saving was off until
	 *  now, so the page still shows its default. */
	onLayout: (read: LayoutRead, wasRefused: boolean) => void;
	/** Gets the session in the same turn that its listeners are added. A returned promise would settle a microtask
	 *  later, and a page that left in between could not stop it. */
	started: (session: WorkbenchSession) => void;
}

/** Starts nothing when `left` says that the page has gone while the store was opening. */
export async function startWorkbench(
	opening: Promise<WorkbenchStore>,
	hooks: SessionHooks,
	left: () => boolean,
): Promise<void> {
	const store = await opening;
	if (left()) return;

	const autosave = new LayoutAutosave(store, undefined, (detail) =>
		hooks.onLayout({ status: 'unreadable', detail }, false),
	);
	const restored = autosave.restore();
	const views = new DockViews(viewsOf(store), hooks.snapshot);
	void views.refresh();

	const stopWatching = store.onChange(() => {
		const wasRefused = !autosave.saving;
		void views.refresh();
		hooks.onLayout(autosave.recheck(), wasRefused);
	});

	hooks.started({
		store,
		autosave,
		views,
		restored,
		stop() {
			stopWatching();
			autosave.dispose();
		},
	});
}
