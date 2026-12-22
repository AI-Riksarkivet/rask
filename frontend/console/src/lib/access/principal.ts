/**
 * The principal key a stored subject names, which is the form every access door takes. The store holds a
 * person or a machine as `user:<id>` with the id percent-encoded. A userset (`role:<id>#assignee`) is
 * returned as written.
 */
export function principalKey(subject: string): string {
	if (!subject.startsWith('user:')) return subject;
	const id = subject.slice('user:'.length);
	try {
		return decodeURIComponent(id);
	} catch {
		return id;
	}
}

/** The inverse of {@link principalKey}. The catalog encodes every character outside `A-Za-z0-9_.-~`, so also
 *  the ones `encodeURIComponent` leaves. */
export function storeSubject(key: string): string {
	const encoded = encodeURIComponent(key).replace(
		/[!'()*]/g,
		(c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`,
	);
	return `user:${encoded}`;
}
