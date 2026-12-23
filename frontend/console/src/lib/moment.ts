/** `22 Dec, 03:14` in the reader's time zone, with the year where it is not this one. */
export function shortMoment(at: string, now: Date = new Date()): string {
	const date = new Date(at);
	const day = date.toLocaleDateString('en-GB', {
		day: 'numeric',
		month: 'short',
		...(date.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
	});
	return `${day}, ${date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}`;
}
