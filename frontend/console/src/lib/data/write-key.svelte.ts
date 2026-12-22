// The Idempotency-Key of a row write, kept while the same rows are retried.
//
// A write that got no answer may still have committed. Under the same key the catalog answers the first response and
// writes nothing again; under a new key an append lands twice. Changed rows need a new key, or the catalog answers the
// old response and never writes them.

/** Whether the write may still commit, or may be retried: no answer (0), a conflict (409) or a fault (5xx). */
function unsettled(status: number): boolean {
	return status === 0 || status === 409 || status >= 500;
}

export class WriteKey {
	#held = $state<{ key: string; rows: string } | undefined>(undefined);

	/** Whether a write of `rows` waits to be retried. */
	pending(rows: string): boolean {
		return this.#held?.rows === rows;
	}

	/** The key to send `rows` with. */
	take(rows: string): string {
		if (this.#held?.rows !== rows) this.#held = { key: crypto.randomUUID(), rows };
		return this.#held.key;
	}

	/** Call with each write's outcome. */
	settle(outcome: { ok: true } | { ok: false; status: number }): void {
		if (outcome.ok || !unsettled(outcome.status)) this.#held = undefined;
	}
}
