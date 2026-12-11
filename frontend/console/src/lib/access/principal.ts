/**
 * The principal key a stored subject names: the form every access door takes back, and the one a
 * person reads and pastes. The store holds a person as `user:<id>` with the id percent-encoded (the
 * catalog's `subject_of` decodes it), so a service account's `:` arrives as `%3A`. A userset
 * (`role:<id>#assignee`, `project:<p>#member`) is already its own key and passes as written, as does
 * an id that is not a valid escape sequence.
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

/**
 * The stored subject a principal key names: `user:` and the key percent-encoded as the catalog stores
 * it (every character outside `A-Za-z0-9_.-~` encoded), the inverse of `principalKey`.
 */
export function storeSubject(key: string): string {
	const encoded = encodeURIComponent(key).replace(
		/[!'()*]/g,
		(c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`,
	);
	return `user:${encoded}`;
}
