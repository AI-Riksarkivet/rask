const WORDS: Readonly<Record<number, string>> = {
	401: 'you are not signed in',
	403: 'the catalog refused it',
	404: 'the catalog does not have it',
	429: 'the catalog is busy',
	502: 'the catalog could not be reached through the gateway',
	503: 'the catalog is unavailable',
	504: 'the catalog did not answer in time',
};

/** Why a read gave nothing, with the status a reader can quote. It goes after a colon and takes no full stop. */
export function failedInWords({ status, detail }: { status: number; detail?: string }): string {
	if (status === 0) return 'the catalog could not be reached';
	// A 5xx's detail is only its status in words.
	const other =
		status >= 500
			? 'the catalog failed'
			: detail
				? `the catalog says “${detail}”`
				: 'the catalog refused it';
	return `${WORDS[status] ?? other} (HTTP ${status})`;
}
