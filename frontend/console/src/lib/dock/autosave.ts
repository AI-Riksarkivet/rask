/**
 * Saves the workbench's layout after each change.
 *
 * A stored layout that cannot be read is never overwritten: saving stays off until the person resets the layout.
 * A drag changes the layout on every pointer move, so saves are debounced; `flush` writes a pending one when the page
 * goes.
 */
import type { LayoutConfig } from 'horizon-layout';
import type { LayoutRead } from './layout.ts';

export interface LayoutStore {
	loadLayout(): LayoutRead;
	saveLayout(layout: LayoutConfig): boolean;
	reset(layout: LayoutConfig): boolean;
}

export class LayoutAutosave {
	#store: LayoutStore;
	#debounceMs: number;
	#timer: ReturnType<typeof setTimeout> | null = null;
	#pending: LayoutConfig | null = null;
	#refuseToSave = false;
	/** Called with the reason when a save finds the stored layout unreadable. */
	#onRefused: (detail: string) => void;

	constructor(
		store: LayoutStore,
		debounceMs = 400,
		onRefused: (detail: string) => void = () => {},
	) {
		this.#store = store;
		this.#debounceMs = debounceMs;
		this.#onRefused = onRefused;
	}

	restore(): LayoutRead {
		return this.recheck();
	}

	/** Reads the stored layout, which another tab may have changed, and turns saving on or off by whether it can be
	 *  read. */
	recheck(): LayoutRead {
		const read = this.#store.loadLayout();
		this.#refuseToSave = read.status === 'unreadable';
		return read;
	}

	get saving(): boolean {
		return !this.#refuseToSave;
	}

	schedule(layout: LayoutConfig): void {
		if (this.#refuseToSave) return;
		if (this.#timer !== null) clearTimeout(this.#timer);
		this.#pending = layout;
		this.#timer = setTimeout(() => this.flush(), this.#debounceMs);
	}

	/** Writes a pending save now. */
	flush(): void {
		if (this.#timer !== null) clearTimeout(this.#timer);
		this.#timer = null;
		const layout = this.#pending;
		this.#pending = null;
		if (layout === null || this.#refuseToSave) return;
		if (this.#store.saveLayout(layout)) return;
		// Refused, because the stored document became unreadable since it was last read.
		const read = this.recheck();
		if (read.status === 'unreadable') this.#onRefused(read.detail);
	}

	/** Overwrites the stored layout, even one that cannot be read, and turns saving on. */
	reset(layout: LayoutConfig): void {
		if (this.#store.reset(layout)) this.#refuseToSave = false;
	}

	dispose(): void {
		this.flush();
	}
}
