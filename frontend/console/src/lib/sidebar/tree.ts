/** Why one level of the sidebar's tree could not be read, in words: unreachable, hidden, or the status. */
export function failedRead(failure: { status: number }): string {
	if (failure.status === 0) return 'the catalog could not be reached';
	if (failure.status === 403 || failure.status === 404) return 'not visible to you';
	return `HTTP ${failure.status}`;
}
