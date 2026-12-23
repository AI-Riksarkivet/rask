/** What `now` gives, and while it gives `null` what it gave last: a dialog still shows what it was about as it closes. */
export function lastOf<T>(now: () => T | null): () => T | null {
	let last: T | null = null;
	const held = $derived((last = now() ?? last));
	return () => held;
}
