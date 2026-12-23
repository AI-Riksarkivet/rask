// A file in a cell of the preview: a picture, a sound, a film or anything else a table holds as bytes.
import { requestPart, type ApiFailure } from '#lib/api/client.ts';
import { Turns } from '#lib/turns.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import { kindOf, type FileKind } from './file-kind.ts';

/** How much of a file is read to show it in its cell. */
const START_BYTES = 2 * 1024 * 1024;

/** The beginnings read at once, in every preview on the page. */
const turns = new Turns(4);

type Bytes = Uint8Array<ArrayBuffer>;

/** Where the catalog serves a cell's bytes. `row` is counted from 0 in the version, whose rows never change; without a
 *  version it is counted in the newest. */
export type CellPlace = {
	table: string;
	version: number | undefined;
	column: string;
	row: number;
};

function doorOf({ table, version, column, row }: CellPlace): string {
	const query = new URLSearchParams({ column, row: String(row) });
	if (version !== undefined) query.set('version', String(version));
	return `management/v1/table/${encodeURIComponent(table)}/blobs?${query.toString()}`;
}

export class CellFile {
	/** `null` where its bytes came with the row. */
	readonly #door: string | null;
	#parts = $state.raw<readonly Bytes[]>([]);
	/** In bytes; `null` while it is not known. */
	size = $state<number | null>(null);
	/** Why the last read ended before its time. */
	failure = $state.raw<ApiFailure | null>(null);
	/** Whether it is being read to its end. */
	reading = $state(false);

	/** How many of its bytes are here. */
	readonly arrived = $derived(this.#parts.reduce((sum, part) => sum + part.length, 0));
	/** `null` until its beginning is here. */
	readonly kind: FileKind | null = $derived(this.#parts[0] ? kindOf(this.#parts[0]) : null);
	/** The file, once all of it is here. */
	readonly blob: Blob | null = $derived(
		this.kind !== null && this.arrived === this.size
			? new Blob([...this.#parts], { type: this.kind.mime })
			: null,
	);

	/** Aborts the read of its beginning, or gives up its turn. */
	#begin: AbortController | null = null;
	#begun = false;
	/** Aborts the read to its end. */
	#rest: AbortController | null = null;
	#holders = 0;

	private constructor(door: string | null, size: number | null, bytes?: Bytes) {
		this.#door = door;
		this.size = size;
		if (bytes !== undefined) this.#parts = [bytes];
	}

	/** One whose bytes came with the row. */
	static held(bytes: Uint8Array): CellFile {
		return new CellFile(null, bytes.length, bytes as Bytes);
	}
	/** One the catalog is asked for. Its size may not be known yet. */
	static at(place: CellPlace, size: number | null): CellFile {
		return new CellFile(doorOf(place), size);
	}

	/** Reads its beginning when it is its turn. A read that failed is made again only by {@link again}. */
	look(): void {
		if (this.failure === null) this.#ask();
	}

	/** Reads what the failed read did not. Its failure stands until something has come. */
	again(): void {
		if (this.kind === null) this.#ask();
		else void this.readOn();
	}

	#ask(): void {
		const door = this.#door;
		if (door === null || this.kind !== null || this.#begin !== null || this.size === 0) return;
		const begin = new AbortController();
		this.#begin = begin;
		this.#begun = false;
		turns
			.take(() => {
				this.#begun = true;
				return this.#readStart(door, begin.signal);
			}, begin.signal)
			// It gave up its turn.
			.catch(() => undefined)
			.finally(() => {
				if (this.#begin === begin) this.#begin = null;
			});
	}

	/** Gives up its turn, where that has not come yet. */
	lookAway(): void {
		if (this.#begun) return;
		this.#begin?.abort();
		this.#begin = null;
	}

	async #readStart(door: string, signal: AbortSignal): Promise<void> {
		const runs: Bytes[] = [];
		const answer = await requestPart(
			CATALOG_API,
			door,
			{ from: 0, to: START_BYTES - 1 },
			(bytes) => void runs.push(bytes),
			signal,
		);
		// One array, since its kind is read off the first one, and the first run to come may be of any length.
		const start = new Uint8Array(await new Blob(runs).arrayBuffer());
		if (signal.aborted) return;
		if (answer.ok) {
			this.failure = null;
			this.#parts = [start];
			this.size = answer.data.size;
		} else this.failure = answer;
	}

	/** Reads on to its end, from where the last read stopped. */
	async readOn(): Promise<void> {
		if (this.#door === null || this.kind === null || this.reading || this.blob !== null) return;
		const rest = new AbortController();
		this.#rest = rest;
		this.reading = true;
		const answer = await requestPart(
			CATALOG_API,
			this.#door,
			{ from: this.arrived },
			(bytes) => {
				this.failure = null;
				this.#parts = [...this.#parts, bytes];
			},
			rest.signal,
		);
		if (this.#rest !== rest) return;
		this.reading = false;
		if (!answer.ok && !rest.signal.aborted) this.failure = answer;
	}

	stop(): void {
		this.#rest?.abort();
	}

	/** Keeps its bytes in memory until the function this returns is called. */
	hold(): () => void {
		this.#holders += 1;
		return () => {
			this.#holders -= 1;
			if (this.#holders === 0) this.#letGo();
		};
	}

	/** Lets go of all but its beginning. */
	putBack(): void {
		this.stop();
		this.#rest = null;
		this.reading = false;
		if (this.#parts.length > 1) this.#parts = this.#parts.slice(0, 1);
	}

	#letGo(): void {
		this.#begin?.abort();
		this.#begin = null;
		this.failure = null;
		this.putBack();
		if (this.#door !== null) this.#parts = [];
	}
}
