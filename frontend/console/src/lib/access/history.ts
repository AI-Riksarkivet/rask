// The recent queries of the access explorer. It replaces its history entry on every query, so the back
// button cannot walk them.
//
// An entry holds only the query string the address bar already showed. Verdicts and tuples must not be
// stored: every script on the origin can read localStorage.

const KEY = 'rask.access.history.v1';

const MAX = 12;

export type HistoryEntry = {
	/** The query string as `Explorer.pushUrl` wrote it. */
	query: string;
	label: string;
	/** Epoch ms. */
	at: number;
};

/** `localStorage` throws where the browser refuses storage; the page then has no history. */
function storage(): Storage | null {
	try {
		if (typeof localStorage === 'undefined') return null;
		return localStorage;
	} catch {
		return null;
	}
}

function describeQuery(query: string): string {
	const q = new URLSearchParams(query);
	const kind = q.get('q') ?? 'why';
	const user = q.get('user') ?? '';
	const relation = q.get('relation') ?? '';
	const object = q.get('object') ?? '';
	const type = q.get('type') ?? '';
	if (q.get('view') === 'model') return 'model schema';
	if (kind === 'what') return `what can ${user || '?'} do (${relation || '?'} on ${type || '?'})`;
	if (kind === 'who') return `who can ${relation || '?'} ${object || '?'}`;
	return `why ${user || '?'} ${relation || '?'} ${object || '?'}`;
}

export function loadHistory(): HistoryEntry[] {
	const store = storage();
	if (!store) return [];
	try {
		const raw = store.getItem(KEY);
		if (!raw) return [];
		const parsed: unknown = JSON.parse(raw);
		if (!Array.isArray(parsed)) return [];
		return parsed
			.filter(
				(e): e is HistoryEntry =>
					!!e &&
					typeof e === 'object' &&
					typeof (e as HistoryEntry).query === 'string' &&
					typeof (e as HistoryEntry).label === 'string' &&
					typeof (e as HistoryEntry).at === 'number',
			)
			.slice(0, MAX);
	} catch {
		return [];
	}
}

/** Record a query and return the new list, newest first. A question asked before moves to the front, and an
 *  empty query is not recorded. */
export function recordQuery(query: string): HistoryEntry[] {
	const meaningful = new URLSearchParams(query);
	meaningful.delete('run');
	if ([...meaningful].every(([, v]) => !v)) return loadHistory();

	const entry: HistoryEntry = { query, label: describeQuery(query), at: Date.now() };
	// Compared by label: the query string also carries `seed`, which the answer moves.
	const next = [entry, ...loadHistory().filter((e) => e.label !== entry.label)].slice(0, MAX);
	const store = storage();
	try {
		store?.setItem(KEY, JSON.stringify(next));
	} catch {
		// The quota is full or storage is denied: the returned list still serves this page.
	}
	return next;
}

export function clearHistory(): HistoryEntry[] {
	try {
		storage()?.removeItem(KEY);
	} catch {
		/* see recordQuery */
	}
	return [];
}
