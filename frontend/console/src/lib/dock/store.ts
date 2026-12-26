/**
 * Keeps a person's workbench layout, named views and last table in `localStorage`, or in memory where the browser
 * refuses storage.
 *
 * Signing out does not clear them, so the key holds a hash of the person's id, and of the lakehouse only that table's id
 * may be stored here, never what a read answered. What is stored but cannot be read is not overwritten until the person resets it.
 */
import {
	readStoredLayout,
	type LayoutConfig,
	type LayoutRead,
	type LayoutStore,
} from '@ui-kit/core/dock';
import { PANEL_IDS } from './panels.ts';

const PREFIX = 'rask-workbench:';
const ANONYMOUS = `${PREFIX}local`;

export interface StoredView {
	readonly id: string;
	readonly name: string;
	/** Unchecked; read it with `readStoredLayout`. */
	readonly layout: unknown;
	/** ISO 8601. */
	readonly updated: string;
}

export type ViewsRead =
	| { readonly status: 'ok'; readonly views: StoredView[] }
	| { readonly status: 'unreadable'; readonly detail: string };

interface Document {
	layout?: unknown;
	views?: unknown;
	table?: unknown;
}

function isView(value: unknown): value is StoredView {
	if (typeof value !== 'object' || value === null) return false;
	const v = value as Record<string, unknown>;
	return typeof v.id === 'string' && typeof v.name === 'string' && typeof v.updated === 'string';
}

type Read = { readonly doc: Document } | { readonly broken: string };

export class WorkbenchStore implements LayoutStore {
	readonly #key: string;
	readonly #storage: () => Storage;
	/** What this page last read or wrote, and the only copy while storage is refused. */
	#doc: Document = {};
	#persistent = true;
	/** Called after this page's own reset: the browser sends its `storage` event to the other tabs only. */
	readonly #resetListeners = new Set<() => void>();

	constructor(key: string, storage: () => Storage) {
		this.#key = key;
		this.#storage = storage;
		this.#read();
	}

	/** False when the browser refuses storage, so the layout and views are lost when the page closes. */
	get persistent(): boolean {
		return this.#persistent;
	}

	/** Reads what is stored now. Every write starts from this, because another tab writes the same key. */
	#read(): Read {
		if (!this.#persistent) return { doc: this.#doc };
		let raw: string | null;
		try {
			raw = this.#storage().getItem(this.#key);
		} catch {
			this.#persistent = false;
			return { doc: this.#doc };
		}
		if (raw === null) return { doc: {} };
		try {
			const parsed: unknown = JSON.parse(raw);
			if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
				throw new Error('not an object');
			}
			this.#doc = parsed as Document;
			return { doc: this.#doc };
		} catch (e) {
			return {
				broken: `the stored workbench is not JSON this console can read (${e instanceof Error ? e.message : String(e)})`,
			};
		}
	}

	loadLayout(): LayoutRead {
		const read = this.#read();
		if ('broken' in read) return { status: 'unreadable', detail: read.broken };
		if (read.doc.layout === undefined) return { status: 'absent' };
		return readStoredLayout(read.doc.layout, PANEL_IDS);
	}

	loadViews(): ViewsRead {
		const read = this.#read();
		if ('broken' in read) return { status: 'unreadable', detail: read.broken };
		const views = read.doc.views ?? [];
		if (!Array.isArray(views) || !views.every(isView)) {
			return { status: 'unreadable', detail: 'the stored views are not a list of named layouts' };
		}
		return { status: 'ok', views };
	}

	/** False when the stored document is not JSON; nothing is written then. */
	saveLayout(layout: LayoutConfig): boolean {
		return this.#update((doc) => ({ ...doc, layout }));
	}

	/** False when the stored document is not JSON; nothing is written then. */
	saveViews(views: readonly StoredView[]): boolean {
		return this.#update((doc) => ({ ...doc, views: [...views] }));
	}

	/** The table that was on the bench last; null where none was, or where the document cannot be read. */
	loadTable(): string | null {
		const read = this.#read();
		return 'doc' in read && typeof read.doc.table === 'string' ? read.doc.table : null;
	}

	/** False when the stored document is not JSON; nothing is written then. */
	saveTable(table: string): boolean {
		return this.#update((doc) => ({ ...doc, table }));
	}

	/** Replaces the stored layout. A document that is not JSON is replaced whole, its views with it. */
	reset(layout: LayoutConfig): boolean {
		return this.#update((doc) => ({ ...doc, layout }), true);
	}

	/** Deletes every named view. A document that is not JSON is replaced whole, its layout with it. */
	resetViews(): boolean {
		return this.#update((doc) => ({ ...doc, views: [] }), true);
	}

	/** Calls `listener` when another tab writes the document or this page resets it. Returns the unsubscribe. */
	onChange(listener: () => void): () => void {
		this.#resetListeners.add(listener);
		if (typeof window === 'undefined') return () => this.#resetListeners.delete(listener);
		const handle = (event: StorageEvent): void => {
			if (event.key === this.#key || event.key === null) listener();
		};
		window.addEventListener('storage', handle);
		return () => {
			this.#resetListeners.delete(listener);
			window.removeEventListener('storage', handle);
		};
	}

	#update(change: (doc: Document) => Document, isReset = false): boolean {
		const read = this.#read();
		if ('broken' in read && !isReset) return false;
		const next = change('broken' in read ? {} : read.doc);
		this.#doc = next;
		if (this.#persistent) {
			try {
				this.#storage().setItem(this.#key, JSON.stringify(next));
			} catch {
				// The browser refused: a full quota, or site data blocked since the page opened.
				this.#persistent = false;
			}
		}
		if (isReset) for (const listener of this.#resetListeners) listener();
		return true;
	}
}

async function keyFor(principal: string | null): Promise<string> {
	if (principal === null) return ANONYMOUS;
	const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(principal));
	const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
	return `${PREFIX}${hex}`;
}

/** The store of `principal`, or the one shared store when it is null because sign-in is off. */
export async function openWorkbenchStore(
	principal: string | null,
	storage: () => Storage = () => window.localStorage,
): Promise<WorkbenchStore> {
	try {
		return new WorkbenchStore(await keyFor(principal), storage);
	} catch {
		// Without https there is no `crypto.subtle`, so no key: keep everything in memory.
		return new WorkbenchStore(ANONYMOUS, () => {
			throw new Error('no storage key');
		});
	}
}

/** Every write but `reset` is refused, with null or false, while the stored views cannot be read. */
export interface ViewsStore {
	list(): Promise<ViewsRead>;
	create(name: string, layout: LayoutConfig): Promise<StoredView | null>;
	update(id: string, layout: LayoutConfig): Promise<boolean>;
	rename(id: string, name: string): Promise<boolean>;
	remove(id: string): Promise<boolean>;
	/** Deletes every view, also when they cannot be read. */
	reset(): Promise<boolean>;
}

const newId = (): string =>
	typeof crypto !== 'undefined' && 'randomUUID' in crypto
		? crypto.randomUUID()
		: `v-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

export function viewsOf(
	store: WorkbenchStore,
	now = (): string => new Date().toISOString(),
): ViewsStore {
	const mutate = async (fn: (views: StoredView[]) => StoredView[]): Promise<boolean> => {
		const read = store.loadViews();
		if (read.status === 'unreadable') return false;
		return store.saveViews(fn(read.views));
	};
	return {
		list: async () => store.loadViews(),
		async create(name, layout) {
			const view: StoredView = { id: newId(), name, layout, updated: now() };
			return (await mutate((views) => [view, ...views])) ? view : null;
		},
		update: (id, layout) =>
			mutate((views) => views.map((v) => (v.id === id ? { ...v, layout, updated: now() } : v))),
		rename: (id, name) =>
			mutate((views) => views.map((v) => (v.id === id ? { ...v, name, updated: now() } : v))),
		remove: (id) => mutate((views) => views.filter((v) => v.id !== id)),
		reset: async () => store.resetViews(),
	};
}
