/** The changes over time: which stretch each bar of the chart stands for, and that stretch in words and in an address. */
import { clockTime } from '#lib/moment.ts';

export type Unit = 'hour' | 'day' | 'week';
/** An hour, a day or a week of the reader's clock, by its first moment. */
export type Span = { from: number; unit: Unit };

const MINUTE_MS = 60_000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;

function startOf(at: number, unit: Unit): number {
	const date = new Date(at);
	// Taken off the moment, because setting the clock to a time that comes twice gives the first of the two.
	if (unit === 'hour')
		return at - date.getMinutes() * MINUTE_MS - date.getSeconds() * 1_000 - date.getMilliseconds();
	date.setHours(0, 0, 0, 0);
	// A week starts on Monday.
	if (unit === 'week') date.setDate(date.getDate() - ((date.getDay() + 6) % 7));
	return date.getTime();
}

/** The first moment after the span. A day is not always 24 hours long. */
export function endOf({ from, unit }: Span): number {
	const date = new Date(from);
	if (unit === 'hour') return from + HOUR_MS;
	return date.setDate(date.getDate() + (unit === 'day' ? 1 : 7));
}

/** Hours for a list that reaches back at most four days, days for one of at most 120, and weeks beyond. */
function unitFor(oldest: number, now: number): Unit {
	const days = (now - oldest) / DAY_MS;
	if (days <= 4) return 'hour';
	return days <= 120 ? 'day' : 'week';
}

/** Every span from the one `oldest` is in to the one `now` is in. */
export function spansFrom(oldest: number, now: number): Span[] {
	const unit = unitFor(oldest, now);
	const spans: Span[] = [];
	for (let from = startOf(oldest, unit); from <= now; from = endOf({ from, unit }))
		spans.push({ from, unit });
	return spans;
}

/** How many of `moments` lie in each of `spans`, which follow each other. */
export function countIn(spans: readonly Span[], moments: readonly number[]): number[] {
	const unit = spans[0]?.unit ?? 'hour';
	const counts = new Map<number, number>();
	for (const at of moments) {
		const from = startOf(at, unit);
		counts.set(from, (counts.get(from) ?? 0) + 1);
	}
	return spans.map(({ from }) => counts.get(from) ?? 0);
}

/** `Sun 20 Dec`, with the year where it is not this one. */
const shortDay = (at: number, now: number): string =>
	new Date(at)
		.toLocaleDateString('en-GB', {
			weekday: 'short',
			day: 'numeric',
			month: 'short',
			...(new Date(at).getFullYear() === new Date(now).getFullYear() ? {} : { year: 'numeric' }),
		})
		.replace(',', '');

/** `02:00 CEST`. */
const zonedTime = (at: number): string =>
	new Date(at).toLocaleTimeString('en-GB', {
		hour: '2-digit',
		minute: '2-digit',
		timeZoneName: 'short',
	});

/** Whether the clocks change in the hour from `from` or in the one before it. */
const clocksChangeAt = (from: number): boolean =>
	new Date(from - HOUR_MS).getTimezoneOffset() !== new Date(from + HOUR_MS).getTimezoneOffset();

/** `Sun 20 Dec, 15:00 to 16:00`, with the time zone where the clocks change, `Sun 20 Dec`, or `Mon 14 Dec to Sun 20 Dec`. */
export function spanInWords(span: Span, now: number): string {
	const day = shortDay(span.from, now);
	if (span.unit === 'day') return day;
	const end = endOf(span);
	if (span.unit === 'hour') {
		const time = clocksChangeAt(span.from) ? zonedTime : clockTime;
		return `${day}, ${time(span.from)} to ${time(end)}`;
	}
	return `${day} to ${shortDay(end - 1, now)}`;
}

/** What the axis says under a span: the day where one begins, and the hour in a list of less than a day. */
export function tickOf(spans: readonly Span[], i: number, now: number): string | null {
	const span = spans[i];
	if (span === undefined) return null;
	const hour = new Date(span.from).getHours();
	if (i === 0 || span.unit !== 'hour' || hour === 0) return shortDay(span.from, now);
	return spans.length <= 24 && hour % 3 === 0 ? clockTime(span.from) : null;
}

const DURATIONS = { hour: 'PT1H', day: 'P1D', week: 'P7D' } as const satisfies Record<Unit, string>;
const UNITS = ['hour', 'day', 'week'] as const satisfies readonly Unit[];

/** `2026-12-20T14:00:00Z/PT1H`, an ISO 8601 interval, so that the link means the same in another time zone. */
export const writeSpan = ({ from, unit }: Span): string =>
	`${new Date(from).toISOString().replace('.000Z', 'Z')}/${DURATIONS[unit]}`;

/** `null` for a text that names no span. */
export function readSpan(text: string | null): Span | null {
	const [start = '', duration] = (text ?? '').split('/');
	const from = Date.parse(start);
	const unit = UNITS.find((u) => DURATIONS[u] === duration);
	return unit === undefined || Number.isNaN(from) ? null : { from, unit };
}
