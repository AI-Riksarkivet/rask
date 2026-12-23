const thisYear = (date: Date, now: Date): boolean => date.getFullYear() === now.getFullYear();

/** `14:03` in the reader's time zone. */
export const clockTime = (at: string | number): string =>
	new Date(at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });

/** `22 Dec` in the reader's time zone, with the year where it is not this one. */
export function shortDay(at: string | number, now: Date = new Date()): string {
	const date = new Date(at);
	return date.toLocaleDateString('en-GB', {
		day: 'numeric',
		month: 'short',
		...(thisYear(date, now) ? {} : { year: 'numeric' }),
	});
}

/** `22 Dec, 03:14`. */
export const shortMoment = (at: string | number, now?: Date): string =>
	`${shortDay(at, now)}, ${clockTime(at)}`;

/** `Sunday 20 December`, with the year where it is not this one. */
export function longDay(at: number, now: number): string {
	const date = new Date(at);
	return date
		.toLocaleDateString('en-GB', {
			weekday: 'long',
			day: 'numeric',
			month: 'long',
			...(thisYear(date, new Date(now)) ? {} : { year: 'numeric' }),
		})
		.replace(',', '');
}

/** `Today, Wednesday 23 December`. */
export function dayName(at: number, now: number): string {
	const day = new Date(now);
	const days = [0, 1].map(
		(back) => new Date(day.getFullYear(), day.getMonth(), day.getDate() - back),
	);
	const which = days.findIndex((d) => d.toDateString() === new Date(at).toDateString());
	const prefix = ['Today, ', 'Yesterday, '][which] ?? '';
	return `${prefix}${longDay(at, now)}`;
}
