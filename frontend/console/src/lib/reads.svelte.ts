/**
 * The console's data layer: three browser-side builders for the console's data functions —
 * `query` (a cached, refreshable read), `query.live` (a cursor that advances) and `command` (a
 * write, recorded in the reader's activity log, `activity.svelte.ts`). Each `*.api.ts` module
 * declares its reads and writes with them, and every one reaches its service's door same-origin with
 * the signed-in person's bearer. A component holds a read as
 * `await read()`, `read().current`, `read().refresh()`, and a live cursor as `live().current` and
 * `live().error`.
 *
 * Semantics a caller relies on:
 *  - Calling a read with the same arguments returns the SAME instance, so a write's
 *    `void read().refresh()` updates every holder of that read.
 *  - A call deduplicates a burst (a read settled within {@link FRESH_MS} is reused) and otherwise
 *    re-reads, so opening a page shows the estate as it is now rather than a cached answer.
 *  - A failing read rejects (`error(403, …)` included) and leaves `.current` as it was.
 *  - Calling a read never makes the CALLER depend on the read's own bookkeeping: an effect that calls
 *    `read()` must not re-run because that read started or settled (its `loading`), or a refresh from
 *    anywhere would re-run every effect that once asked for it.
 *  - `.current` may be an answer from an earlier visit, painted at once while the re-read is out. A
 *    holder that must act only on what was read now (an editor that seeds once from it) holds
 *    `read().visit()` and waits for its `settled`.
 */
import { error, isHttpError } from '@sveltejs/kit';
import type { ApiResult } from '#lib/api/client.ts';
import { untrack } from 'svelte';
import { activity, type ActivityOutcome } from './activity.svelte.ts';

/** A read settled this recently is reused by the next call instead of read again. */
const FRESH_MS = 1000;

type Validated<Out> =
	| { value: Out; issues?: undefined }
	| { issues: readonly { message: string }[] };

/** The Standard Schema surface (valibot implements it): what a caller passes is the schema's INPUT,
 *  what the function receives is its OUTPUT, defaults applied. */
type StandardSchema<In, Out> = {
	readonly '~standard': {
		validate: (value: unknown) => Validated<Out> | Promise<Validated<Out>>;
		readonly types?: { readonly input: In; readonly output: Out } | undefined;
	};
};

async function validated<Out>(
	schema: StandardSchema<unknown, Out> | 'unchecked',
	input: unknown,
): Promise<Out> {
	if (schema === 'unchecked') return input as Out;
	const result = await schema['~standard'].validate(input);
	if (result.issues) error(400, result.issues.map((issue) => issue.message).join('; '));
	return result.value;
}

/** One read, held. It is a Promise of its latest read; what is reactive is `.current`, `.error` and
 *  `.loading`. The promise itself is a plain field, so an effect that awaits a read does not come to
 *  depend on it and re-run when the read is refreshed elsewhere. */
class Query<T> implements Promise<T> {
	current = $state.raw<T | undefined>(undefined);
	error = $state.raw<unknown>(undefined);
	loading = $state(false);
	/** How many reads of this instance settled, and how many of those answered: what a {@link Visit}
	 *  compares against to tell an answer read during it from one kept from before. */
	settles = $state(0);
	answers = $state(0);
	#run: () => Promise<T>;
	#promise: Promise<T>;
	#settledAt = 0;
	/** Which start is the latest. Only the latest writes `current`, `error` and `loading`: a refresh
	 *  started while an older read is in flight supersedes it, and the older answer, however late it
	 *  lands, must not overwrite the newer one or clear `loading` while the newer is still out. */
	#generation = 0;

	constructor(run: () => Promise<T>) {
		this.#run = run;
		this.#promise = this.#start();
	}

	#start(): Promise<T> {
		const generation = ++this.#generation;
		const latest = (): boolean => generation === this.#generation;
		this.loading = true;
		const promise = this.#run().then(
			(value) => {
				if (latest()) {
					this.current = value;
					this.error = undefined;
					this.loading = false;
					this.#settledAt = Date.now();
					this.answers += 1;
					this.settles += 1;
				}
				return value;
			},
			(err: unknown) => {
				if (latest()) {
					this.error = err;
					this.loading = false;
					this.#settledAt = Date.now();
					this.settles += 1;
				}
				throw err;
			},
		);
		// A read nobody awaits must not surface as an unhandled rejection; holders see `.error`.
		promise.catch(() => {});
		return promise;
	}

	/** Read again; holders of this instance see the new value. */
	refresh(): Promise<void> {
		this.#promise = this.#start();
		return this.#promise.then(() => undefined);
	}

	/** Re-read unless a read is in flight or settled within {@link FRESH_MS}. */
	touch(): void {
		if (this.loading || Date.now() - this.#settledAt < FRESH_MS) return;
		this.#promise = this.#start();
	}

	/** This read as a visit that starts now sees it (see {@link Visit}). */
	visit(): Visit<T> {
		return new Visit(this);
	}

	// A read IS a promise of its latest value, as a SvelteKit remote query is: `await read()` is how a
	// page holds it, and that is the point rather than an accident.
	// oxlint-disable-next-line unicorn/no-thenable
	get then(): Promise<T>['then'] {
		const promise = this.#promise;
		return promise.then.bind(promise);
	}

	get catch(): Promise<T>['catch'] {
		const promise = this.#promise;
		return promise.catch.bind(promise);
	}

	get finally(): Promise<T>['finally'] {
		const promise = this.#promise;
		return promise.finally.bind(promise);
	}

	readonly [Symbol.toStringTag] = 'Query';
}

/** One visit's view of a read: a page, or a part of one, that must act only on what was read since it
 *  began. `settled` holds once a read counted as this visit's has landed, answered or failed, and
 *  `current` is the answer only when it was read during the visit.
 *
 *  A read in flight when the visit begins is this visit's (calling a read starts one unless an answer
 *  is under {@link FRESH_MS} old). A read idle when it begins settled within that window, which the read
 *  layer already treats as now, so its last settle counts. */
class Visit<T> {
	readonly #read: Query<T>;
	readonly #settlesBefore: number;
	readonly #answersBefore: number;

	constructor(read: Query<T>) {
		this.#read = read;
		const { settles, answers, loading, failed } = untrack(() => ({
			settles: read.settles,
			answers: read.answers,
			loading: read.loading,
			failed: read.error !== undefined,
		}));
		this.#settlesBefore = loading ? settles : settles - 1;
		this.#answersBefore = loading || failed ? answers : answers - 1;
	}

	get settled(): boolean {
		return this.#read.settles > this.#settlesBefore;
	}

	get current(): T | undefined {
		return this.#read.answers > this.#answersBefore ? this.#read.current : undefined;
	}
}

const keyOf = (args: unknown[]): string => JSON.stringify(args);

/** A declared read: call it for the instance its arguments name. `refreshIfRead` re-reads that
 *  instance only if something has read it in this page life, and reads nothing otherwise: what a write
 *  calls for a listing it changed that no surface may hold (a sidebar level nobody opened). */
type Read<A extends unknown[], T> = ((...args: A) => Query<T>) & {
	refreshIfRead(...args: A): void;
	/** Re-read every instance read in this page life, for a write that cannot name which it changed. */
	refreshEveryRead(): void;
};

/** Declare a read. With a schema first, the argument is validated before the read runs. */
export function query<T>(run: () => Promise<T>): Read<[], T>;
export function query<In, Out, T>(
	schema: StandardSchema<In, Out>,
	run: (input: Out) => Promise<T>,
): Read<[In], T>;
export function query<I, T>(schema: 'unchecked', run: (input: I) => Promise<T>): Read<[I], T>;
export function query(
	...declared:
		| [() => Promise<unknown>]
		| [StandardSchema<unknown, unknown> | 'unchecked', (input: unknown) => Promise<unknown>]
): Read<unknown[], unknown> {
	// UNBOUNDED, on purpose. Same arguments, same instance is what lets a write's `read().refresh()`
	// reach every holder; evicting an instance a component still holds would leave that holder on a
	// copy no refresh reaches. The map lives one page life (tokens are in memory, so a reload starts
	// a new one) and grows by the distinct argument sets a person opens in it.
	const instances = new Map<string, Query<unknown>>();
	const [schema, run] = declared.length === 1 ? (['unchecked', declared[0]] as const) : declared;
	const read = (...args: unknown[]) =>
		untrack(() => {
			const key = keyOf(args);
			const held = instances.get(key);
			if (held) {
				held.touch();
				return held;
			}
			const instance = new Query(async () => run(await validated(schema, args[0])));
			instances.set(key, instance);
			return instance;
		});
	return Object.assign(read, {
		refreshIfRead: (...args: unknown[]): void => {
			void instances.get(keyOf(args))?.refresh();
		},
		refreshEveryRead: (): void => {
			for (const instance of instances.values()) void instance.refresh();
		},
	});
}

/** One live cursor: the latest value a generator yielded, read through `.current` (undefined until
 *  the first value), `.connected` and `.error` (set when the generator throws, `error(403, …)`
 *  included). It is deliberately not a promise: a template `await` of a cursor that may not answer
 *  for seconds holds the page's first render batch open until it does, and on Svelte 5.57.3 with
 *  `experimental.async` a state write made in that batch reads as its previous value in a concurrent
 *  batch: bits-ui's sidebar collapsibles, constructed open, render `hidden` (measured 2026-11-11 on a
 *  hard load of `/admin/events`, pinned by `e2e/admin/control-events.spec.ts`). */
class LiveQuery<T> {
	current = $state.raw<T | undefined>(undefined);
	connected = $state(false);
	error = $state.raw<unknown>(undefined);

	constructor(open: () => AsyncGenerator<T>) {
		void this.#pump(open);
	}

	async #pump(open: () => AsyncGenerator<T>): Promise<void> {
		try {
			for await (const value of open()) {
				this.current = value;
				this.connected = true;
			}
		} catch (err) {
			this.error = err;
		} finally {
			this.connected = false;
		}
	}
}

/** Declare a live cursor: a generator the browser runs once per argument set and reads from. */
query.live = function live<A extends unknown[], T>(
	open: (...args: A) => AsyncGenerator<T>,
): (...args: A) => LiveQuery<T> {
	// Unbounded for the reason `query`'s map is; every live read declared today takes no argument,
	// so each holds one instance.
	const instances = new Map<string, LiveQuery<T>>();
	return (...args: A) =>
		untrack(() => {
			const key = keyOf(args);
			let instance = instances.get(key);
			if (!instance) {
				instance = new LiveQuery(() => open(...args));
				instances.set(key, instance);
			}
			return instance;
		});
};

/** What a write is called in the reader's activity log: a short phrase naming the action and its
 *  object ("Drop table bronze$events"), or a function of the caller's input that writes one, with the
 *  principal keys the phrase names beside it when it names any (the bell shows each with its key to
 *  copy). It takes the input as the caller passed it, before validation, so a write the schema refuses
 *  is named too. */
type Named = string | { text: string; principals: readonly string[] };
type Label<In> = string | ((input: In) => Named);

/** What a thrown error says, for the log: a SvelteKit HTTP error (a schema refusal is `error(400, …)`)
 *  keeps its status. */
function thrownFailure(err: unknown): ActivityOutcome {
	if (isHttpError(err)) return { ok: false, status: err.status, detail: err.body.message };
	return { ok: false, status: null, detail: err instanceof Error ? err.message : String(err) };
}

/** Every write answers the shared `ApiResult` union (`#lib/api/client.ts`), whose failure carries the
 *  door's status and detail. */
type WriteResult = ApiResult<unknown>;

/** Declare a write, named for the reader's activity log. With a schema, the argument is validated
 *  before the write runs. Every call records its outcome: a success, an `ApiResult` failure with its
 *  status and detail, or a thrown error, which is recorded and re-thrown. */
export function command<T extends WriteResult>(
	label: string,
	run: () => Promise<T>,
): () => Promise<T>;
export function command<In, Out, T extends WriteResult>(
	label: Label<In>,
	schema: StandardSchema<In, Out>,
	run: (input: Out) => Promise<T>,
): (input: In) => Promise<T>;
export function command<I, T extends WriteResult>(
	label: Label<I>,
	schema: 'unchecked',
	run: (input: I) => Promise<T>,
): (input: I) => Promise<T>;
export function command(
	label: Label<unknown>,
	...declared:
		| [() => Promise<WriteResult>]
		| [StandardSchema<unknown, unknown> | 'unchecked', (input: unknown) => Promise<WriteResult>]
): (input?: unknown) => Promise<WriteResult> {
	const [schema, run] = declared.length === 1 ? (['unchecked', declared[0]] as const) : declared;
	return async (input?: unknown) => {
		const named = typeof label === 'string' ? label : label(input);
		const [name, principals] =
			typeof named === 'string' ? [named, undefined] : [named.text, named.principals];
		let value: WriteResult;
		try {
			value = await run(await validated(schema, input));
		} catch (err) {
			activity.record(name, thrownFailure(err), principals);
			throw err;
		}
		activity.record(
			name,
			value.ok ? { ok: true } : { ok: false, status: value.status, detail: value.detail },
			principals,
		);
		return value;
	};
}
