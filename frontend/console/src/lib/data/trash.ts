import { plural } from '#lib/plural.ts';
import type { TrashEntry } from './remote/catalog.api.ts';

const droppedMs = (entry: TrashEntry): number => Date.parse(entry.dropped_at);

/** The last drop of a name, which may have been dropped more than once. */
export const newestDrop = (entries: readonly TrashEntry[]): TrashEntry | undefined =>
	entries.toSorted((a, b) => droppedMs(b) - droppedMs(a))[0];

const HOUR = 60;
const DAY = 24 * HOUR;

const IN = new Intl.RelativeTimeFormat('en-GB');

/** How long it is until `at`: `in 6 days`, `in 36 hours` or `in 58 minutes`. */
export function timeLeft(at: string, now: number = Date.now()): string {
	const minutes = Math.round((Date.parse(at) - now) / 60_000);
	if (minutes >= 2 * DAY) return IN.format(Math.round(minutes / DAY), 'day');
	if (minutes >= 2 * HOUR) return IN.format(Math.round(minutes / HOUR), 'hour');
	return minutes < 1 ? 'in less than a minute' : IN.format(minutes, 'minute');
}

/** `7 days`, `36 hours` or `58 minutes`; a warehouse may keep what is dropped for a part of a day. */
export function daysInWords(days: number): string {
	const minutes = Math.round(days * DAY);
	if (minutes % DAY === 0) return plural(minutes / DAY, 'day');
	if (minutes >= HOUR) return plural(Math.floor(minutes / HOUR), 'hour');
	return plural(minutes, 'minute');
}
