/** Lets so many run at a time, the others in the order they came. */
export class Turns {
	#free: number;
	readonly #waiting = new Set<() => void>();

	constructor(atOnce: number) {
		this.#free = atOnce;
	}

	/** Runs `run` once it is its turn. Where `signal` aborts before that, it never runs and this rejects. */
	async take<T>(run: () => Promise<T>, signal?: AbortSignal): Promise<T> {
		signal?.throwIfAborted();
		if (this.#free > 0) this.#free -= 1;
		else await this.#turn(signal);
		try {
			return await run();
		} finally {
			const [next] = this.#waiting;
			if (next === undefined) this.#free += 1;
			else next();
		}
	}

	#turn(signal: AbortSignal | undefined): Promise<void> {
		return new Promise((resolve, reject) => {
			const come = (): void => {
				this.#waiting.delete(come);
				resolve();
			};
			this.#waiting.add(come);
			signal?.addEventListener(
				'abort',
				() => {
					if (this.#waiting.delete(come)) reject(signal.reason);
				},
				{ once: true },
			);
		});
	}
}
