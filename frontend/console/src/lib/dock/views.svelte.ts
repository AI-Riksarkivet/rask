/**
 * The saved views, which one is active, and whether the layout on screen still equals it.
 *
 * Changes to the layout never change the active view: they are autosaved as the live layout, and the view is
 * overwritten only by `save`.
 */
import { readStoredLayout, type LayoutConfig, type LayoutRead } from '@ui-kit/core/dock';
import { PANEL_IDS } from './panels.ts';
import type { StoredView, ViewsStore } from './store.ts';

/** JSON with sorted keys, because the dock and the storage may list the same layout's keys in different orders. */
function stableStringify(value: unknown): string {
	return JSON.stringify(value, (_key, v: unknown) => {
		if (v !== null && typeof v === 'object' && !Array.isArray(v)) {
			const rec = v as Record<string, unknown>;
			return Object.fromEntries(
				Object.keys(rec)
					.sort()
					.map((k) => [k, rec[k]]),
			);
		}
		return v;
	});
}

export interface ViewSummary {
	readonly id: string;
	readonly name: string;
	readonly updated: string;
}

export type ViewsPhase = 'loading' | 'ready' | 'unreadable';

export class DockViews {
	#store: ViewsStore;
	/** Reads the layout on screen. */
	#snapshot: () => LayoutConfig | null;

	#views = $state<StoredView[]>([]);
	#activeId = $state<string | null>(null);
	/** The active view's layout when it was applied or last saved. */
	#baseline = $state<string | null>(null);
	/** Counts the layout's changes, so that `dirty` is computed again after each. */
	#revision = $state(0);
	#phase = $state<ViewsPhase>('loading');
	#detail = $state<string | null>(null);
	#busy = $state(false);
	#lastError = $state<string | null>(null);

	constructor(store: ViewsStore, snapshot: () => LayoutConfig | null) {
		this.#store = store;
		this.#snapshot = snapshot;
	}

	/** Newest first. */
	get views(): ViewSummary[] {
		return this.#views.map(({ id, name, updated }) => ({ id, name, updated }));
	}

	get activeId(): string | null {
		return this.#activeId;
	}

	get active(): ViewSummary | null {
		const v = this.#views.find((x) => x.id === this.#activeId);
		return v === undefined ? null : { id: v.id, name: v.name, updated: v.updated };
	}

	get phase(): ViewsPhase {
		return this.#phase;
	}

	/** Why the views could not be read. */
	get detail(): string | null {
		return this.#detail;
	}

	/** True while a write is out. */
	get busy(): boolean {
		return this.#busy;
	}

	/** Why the last write was refused; the next successful one clears it. */
	get lastError(): string | null {
		return this.#lastError;
	}

	/** Whether the layout on screen differs from the active view; false when none is active. */
	get dirty(): boolean {
		if (this.#activeId === null || this.#baseline === null) return false;
		// Read only to be tracked: `#snapshot` may read nothing reactive.
		void this.#revision;
		const live = this.#snapshot();
		return live !== null && stableStringify(live) !== this.#baseline;
	}

	/** Call on every change of the dock's layout. */
	touch(): void {
		this.#revision += 1;
	}

	/** Reads the views again; the active one stays active if it still exists. */
	async refresh(): Promise<void> {
		const read = await this.#store.list();
		if (read.status === 'unreadable') {
			this.#phase = 'unreadable';
			this.#detail = read.detail;
			return;
		}
		this.#views = read.views;
		this.#phase = 'ready';
		this.#detail = null;
		if (this.#activeId !== null && !this.#views.some((v) => v.id === this.#activeId)) {
			this.clearActive();
		}
	}

	/** A view's layout, `absent` when there is no such view. The caller applies the layout and then calls `activate`, so
	 *  that a view that could not be applied is not shown as active. */
	select(id: string): LayoutRead {
		const view = this.#views.find((v) => v.id === id);
		if (view === undefined) return { status: 'absent' };
		return readStoredLayout(view.layout, PANEL_IDS);
	}

	/** Marks a view as active, once its layout is on screen. */
	activate(id: string): void {
		const view = this.#views.find((v) => v.id === id);
		if (view === undefined) return;
		this.#activeId = id;
		this.#baseline = stableStringify(view.layout);
		this.#revision += 1;
	}

	/** Sets `lastError`. */
	report(problem: string): void {
		this.#lastError = problem;
	}

	/** Deletes every view, which is how views that cannot be read are given up. The layout on screen stays. */
	async reset(): Promise<boolean> {
		if (this.#busy) return false;
		this.#busy = true;
		try {
			const ok = await this.#store.reset();
			this.#lastError = ok ? null : 'Reset failed — the views were not changed';
			if (ok) {
				this.clearActive();
				await this.refresh();
			}
			return ok;
		} finally {
			this.#busy = false;
		}
	}

	/** Leaves no view active; the layout on screen stays. */
	clearActive(): void {
		this.#activeId = null;
		this.#baseline = null;
	}

	/** Saves the layout on screen as a new view and makes it active. */
	async saveAs(name: string): Promise<boolean> {
		const layout = this.#snapshot();
		if (layout === null || name.trim() === '') return false;
		return this.#write('Save view', async () => {
			const created = await this.#store.create(name.trim(), layout);
			if (created === null) return false;
			this.#views = [created, ...this.#views];
			this.#activeId = created.id;
			this.#baseline = stableStringify(layout);
			return true;
		});
	}

	/** Overwrites the active view with the layout on screen. */
	async save(): Promise<boolean> {
		const id = this.#activeId;
		const layout = this.#snapshot();
		if (id === null || layout === null) return false;
		return this.#write('Save', async () => {
			if (!(await this.#store.update(id, layout))) return false;
			this.#views = this.#views.map((v) => (v.id === id ? { ...v, layout } : v));
			this.#baseline = stableStringify(layout);
			return true;
		});
	}

	async rename(id: string, name: string): Promise<boolean> {
		if (name.trim() === '') return false;
		return this.#write('Rename', async () => {
			if (!(await this.#store.rename(id, name.trim()))) return false;
			this.#views = this.#views.map((v) => (v.id === id ? { ...v, name: name.trim() } : v));
			return true;
		});
	}

	async remove(id: string): Promise<boolean> {
		return this.#write('Delete', async () => {
			if (!(await this.#store.remove(id))) return false;
			this.#views = this.#views.filter((v) => v.id !== id);
			if (this.#activeId === id) this.clearActive();
			return true;
		});
	}

	/** Refuses while the views cannot be read or another write is out. */
	async #write(op: string, fn: () => Promise<boolean>): Promise<boolean> {
		if (this.#phase === 'unreadable') {
			this.#lastError = `${op} refused — the library is unreadable`;
			return false;
		}
		if (this.#busy) return false;
		this.#busy = true;
		try {
			const ok = await fn();
			this.#lastError = ok ? null : `${op} failed — not saved`;
			return ok;
		} finally {
			this.#busy = false;
		}
	}
}
