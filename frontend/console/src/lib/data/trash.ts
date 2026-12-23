import type { TrashEntry } from './remote/catalog.api.ts';

const droppedMs = (entry: TrashEntry): number => Date.parse(entry.dropped_at);

/** The last drop of a name, which may have been dropped more than once. */
export const newestDrop = (entries: readonly TrashEntry[]): TrashEntry | undefined =>
	entries.toSorted((a, b) => droppedMs(b) - droppedMs(a))[0];
