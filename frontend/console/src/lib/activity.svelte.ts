/**
 * What the bell lists: the outcome of every write (`command` in `reads.svelte.ts`) the signed-in person made
 * in this tab. No service reads it or is sent it.
 *
 * It is kept in `sessionStorage` under the person's principal, because the next person on the same browser
 * profile would find it in `localStorage`. Where storage is refused it is kept in memory. Sign-out
 * forgets it.
 */
import type { ActivityEntry as ShownEntry } from '@ui-kit/core/activity-center';
import * as v from 'valibot';
import { unconfirmed } from './api/client.ts';
import { auth } from './auth.svelte.ts';

export const MAX_ENTRIES = 100;
export const MAX_AGE_MS = 24 * 60 * 60 * 1000;

const KEY_PREFIX = 'rask.activity:';
/** The one log of a stack that signs nobody in. */
const ANONYMOUS = '';
/** The log of a page whose sign-in is still completing; never written to storage. */
const NO_SESSION = '\0';

const OutcomeSchema = v.variant('ok', [
	v.object({ ok: v.literal(true) }),
	/** `status` is what the door answered, 0 when it was unreachable, `null` when the write threw. */
	v.object({ ok: v.literal(false), status: v.nullable(v.number()), detail: v.string() }),
]);
export type ActivityOutcome = v.InferOutput<typeof OutcomeSchema>;

const EntrySchema = v.intersect([
	v.object({
		id: v.string(),
		label: v.string(),
		at: v.number(),
		/** The principal keys the label names. */
		principals: v.optional(v.array(v.string())),
	}),
	OutcomeSchema,
]);
export type ActivityEntry = v.InferOutput<typeof EntrySchema>;

const StoredSchema = v.object({ entries: v.array(EntrySchema), lastOpened: v.number() });
type Stored = v.InferOutput<typeof StoredSchema>;

const EMPTY: Stored = { entries: [], lastOpened: 0 };

/** The entries kept at `now`; `entries` is newest first. */
export function prune(entries: readonly ActivityEntry[], now: number): ActivityEntry[] {
	return entries.filter((entry) => now - entry.at < MAX_AGE_MS).slice(0, MAX_ENTRIES);
}

/** An entry as the bell shows it, with how the write ended in words. */
export function bellEntry(entry: ActivityEntry): ShownEntry & Pick<ActivityEntry, 'principals'> {
	const { id, label, at, principals } = entry;
	const written = { id, label, at, principals };
	if (entry.ok) return { ...written, outcome: 'succeeded' };
	const { status, detail } = entry;
	if (status === null) return { ...written, outcome: 'failed', detail };
	// Where nothing answered, the detail is the browser's own error.
	if (status === 0)
		return { ...written, outcome: 'unconfirmed', outcomeText: 'Not confirmed (no answer)' };
	return unconfirmed({ status })
		? { ...written, outcome: 'unconfirmed', outcomeText: `Not confirmed (HTTP ${status})`, detail }
		: { ...written, outcome: 'failed', outcomeText: `Failed (HTTP ${status})`, detail };
}

/** The log this page holds; storage only carries it across a reload. Not reactive: `ActivityLog`'s revision
 *  is the signal. */
const memory = new Map<string, Stored>();

function storage(): Storage | null {
	try {
		return window.sessionStorage;
	} catch {
		return null;
	}
}

/** A principal's log: from memory, else what storage kept from before a reload. */
function load(principal: string): Stored {
	const held = memory.get(principal);
	if (held) return held;
	let stored: Stored = EMPTY;
	try {
		const raw = storage()?.getItem(KEY_PREFIX + principal);
		if (raw) {
			const read = v.safeParse(StoredSchema, JSON.parse(raw));
			if (read.success) stored = read.output;
		}
	} catch {
		// Unreadable storage or a corrupt entry: start empty.
	}
	memory.set(principal, stored);
	return stored;
}

function save(principal: string, stored: Stored): void {
	memory.set(principal, stored);
	try {
		storage()?.setItem(KEY_PREFIX + principal, JSON.stringify(stored));
	} catch {
		// Storage refused (quota, blocked): memory keeps the log for this page's life.
	}
}

class ActivityLog {
	/** Moved by every write, so what is derived from the log reads it again. */
	#revision = $state(0);

	/** Whose log this is; `null` while sign-in is completing. */
	readonly #principal = $derived(auth.enabled ? (auth.session?.sub ?? null) : ANONYMOUS);

	readonly #stored = $derived.by((): Stored => {
		void this.#revision;
		const principal = this.#principal;
		return principal === null ? (memory.get(NO_SESSION) ?? EMPTY) : load(principal);
	});

	/** Newest first. */
	get entries(): ActivityEntry[] {
		return prune(this.#stored.entries, Date.now());
	}

	/** The entries recorded since the panel was last opened. */
	get unread(): number {
		const lastOpened = this.#stored.lastOpened;
		return this.entries.filter((entry) => entry.at > lastOpened).length;
	}

	#write(next: Stored): void {
		const principal = this.#principal;
		if (principal === null) memory.set(NO_SESSION, next);
		else save(principal, next);
		this.#revision++;
	}

	record(label: string, outcome: ActivityOutcome, principals?: readonly string[]): void {
		const now = Date.now();
		const entry: ActivityEntry = {
			id: crypto.randomUUID(),
			label,
			at: now,
			...(principals?.length ? { principals: [...principals] } : {}),
			...outcome,
		};
		const stored = this.#stored;
		this.#write({ ...stored, entries: prune([entry, ...stored.entries], now) });
	}

	markRead(): void {
		const stored = this.#stored;
		this.#write({ ...stored, lastOpened: Date.now() });
	}

	/** Empty this person's log. */
	clear(): void {
		this.#write(EMPTY);
	}

	/** Forget every log this tab holds, whoever's it is; for sign-out. */
	forget(): void {
		memory.clear();
		const store = storage();
		try {
			if (store) {
				const keys = Array.from({ length: store.length }, (_, index) => store.key(index));
				for (const key of keys) if (key?.startsWith(KEY_PREFIX)) store.removeItem(key);
			}
		} catch {
			// Storage unreadable: nothing of the log was kept there.
		}
		this.#revision++;
	}
}

export const activity = new ActivityLog();
