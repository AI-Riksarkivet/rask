/**
 * The console's data layer: `query` (a cached, refreshable read), `query.live` (a cursor that advances) and
 * `command` (a write, recorded in the reader's activity log).
 *
 * What a caller relies on:
 *  - Calling a read with the same arguments returns the same instance, so a write's
 *    `read.refreshIfRead()` updates every holder of it.
 *  - A call reuses a read settled within {@link FRESH_MS} and otherwise reads again, so `read().refresh()`
 *    can send two requests.
 *  - Once a read has been answered, a later one that is not changes neither `.current` nor `.error`. A page may hold what
 *    the reader has typed, or say how a write went, and a "could not be read" in its place would take that away. The read
 *    stands in {@link unanswered} until it is answered, and `OutOfDate.svelte` says so and reads it again.
 *  - An effect that calls `read()` does not re-run when that read starts or settles.
 *  - `.current` may be an answer from an earlier visit, shown while the new read is out. A holder that
 *    must act only on what was read now holds `read().visit()` and waits for its `settled`.
 */
import { error, isHttpError } from '@sveltejs/kit';
import { unconfirmed, type ApiResult } from '#lib/api/client.ts';
import { untrack } from 'svelte';
import { SvelteSet } from 'svelte/reactivity';
import { activity, type ActivityOutcome } from './activity.svelte.ts';

/** A read settled this recently is reused by the next call instead of read again. */
const FRESH_MS = 1000;

type Validated<Out> =
	| { value: Out; issues?: undefined }
	| { issues: readonly { message: string }[] };

/** The Standard Schema surface, which valibot implements: a caller passes `In`, and the function receives
 *  `Out`, defaults applied. */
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

/** Whether a read came back without an answer: its value, or a part of a value made of several requests. A 401 and a 429
 *  are none either, because the catalog did not look at what was asked. */
function gotNoAnswer(value: unknown): boolean {
	if (typeof value !== 'object' || value === null) return false;
	const parts: unknown[] = 'ok' in value ? [value] : Object.values(value).flat();
	return parts.some(
		(part) =>
			typeof part === 'object' &&
			part !== null &&
			'ok' in part &&
			part.ok === false &&
			'status' in part &&
			typeof part.status === 'number' &&
			([401, 429].includes(part.status) || unconfirmed({ status: part.status })),
	);
}

/** The reads whose last read got no answer, while `.current` holds an earlier one. */
export const unanswered = new SvelteSet<Query<unknown>>();

/** One read, held: a promise of what it last came back with, with `.current`, `.error` and `.loading` reactive.
 *  The promise is a plain field, so an effect that awaits a read does not re-run when it is refreshed. */
class Query<T> implements Promise<T> {
	/** The last answer, or a failure while there has been none. */
	current = $state.raw<T | undefined>(undefined);
	/** What the read threw, while there has been no answer. */
	error = $state.raw<unknown>(undefined);
	loading = $state(false);
	/** What the last read came back with, an answer or not; `undefined` where it threw. */
	outcome = $state.raw<T | undefined>(undefined);
	/** How many reads have settled, and which of them, counted from 1, was the last to be answered. */
	settles = $state(0);
	answeredAt = $state(0);
	#run: () => Promise<T>;
	#promise: Promise<T>;
	#settledAt = 0;
	/** Which start is the latest. Only that one writes the state: an older read's late answer must not
	 *  overwrite a newer one, or clear `loading` while the newer is out. */
	#generation = 0;

	constructor(run: () => Promise<T>) {
		this.#run = run;
		this.#promise = this.#start();
	}

	#settle(answered: boolean, value: T | undefined, thrown?: unknown): void {
		this.settles += 1;
		this.outcome = value;
		if (answered) this.answeredAt = this.settles;
		if (answered || this.answeredAt === 0) {
			this.current = value;
			this.error = thrown;
			unanswered.delete(this);
		} else unanswered.add(this);
		this.loading = false;
		this.#settledAt = Date.now();
	}

	#start(): Promise<T> {
		const generation = ++this.#generation;
		const latest = (): boolean => generation === this.#generation;
		this.loading = true;
		const promise = this.#run().then(
			(value) => {
				if (latest()) this.#settle(!gotNoAnswer(value), value);
				return value;
			},
			(err: unknown) => {
				if (latest()) this.#settle(false, undefined, err);
				throw err;
			},
		);
		// A read nobody awaits must not surface as an unhandled rejection; holders see `.error`.
		promise.catch(() => {});
		return promise;
	}

	refresh(): Promise<void> {
		this.#promise = this.#start();
		const done = this.#promise.then(() => undefined);
		// This is a promise of its own, so what settles the read in `#start` does not settle it.
		done.catch(() => {});
		return done;
	}

	/** Re-read unless a read is in flight or settled within {@link FRESH_MS}. */
	touch(): void {
		if (this.loading || Date.now() - this.#settledAt < FRESH_MS) return;
		this.#promise = this.#start();
	}

	/** A {@link Visit} of this read that starts now. */
	visit(): Visit<T> {
		return new Visit(this);
	}

	// oxlint-disable-next-line unicorn/no-thenable -- a page holds a read with `await read()`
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

/** A read as seen by a page that must act only on what was read since it opened. `settled` is true once a
 *  read of this visit has answered or failed. `current` is the last answer of this visit, or what its last read
 *  came back with while there has been none.
 *
 *  A read in flight when the visit begins counts as this visit's. An idle one settled within
 *  {@link FRESH_MS}, or the call would have started another, so its last read counts too. */
class Visit<T> {
	readonly #read: Query<T>;
	/** How many reads had settled before the first that counts. */
	readonly #before: number;

	constructor(read: Query<T>) {
		this.#read = read;
		this.#before = untrack(() => (read.loading ? read.settles : read.settles - 1));
	}

	get settled(): boolean {
		return this.#read.settles > this.#before;
	}

	get current(): T | undefined {
		if (this.#read.answeredAt > this.#before) return this.#read.current;
		return this.settled ? this.#read.outcome : undefined;
	}
}

const keyOf = (args: unknown[]): string => JSON.stringify(args);

/** A declared read: call it for the instance its arguments name. */
type Read<A extends unknown[], T> = ((...args: A) => Query<T>) & {
	/** After a write: re-read the instance if anything has read it since the page loaded, else do nothing. */
	refreshIfRead(...args: A): void;
	/** After a write that cannot name each instance it changed: re-read every one, or those whose arguments `which`
	 *  picks. */
	refreshEveryRead(which?: (...args: A) => boolean): void;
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
	// Unbounded: a component holding an evicted instance would keep a copy that no refresh reaches. A
	// reload starts a new map.
	const instances = new Map<string, { args: unknown[]; read: Query<unknown> }>();
	const [schema, run] = declared.length === 1 ? (['unchecked', declared[0]] as const) : declared;
	const read = (...args: unknown[]) =>
		untrack(() => {
			const key = keyOf(args);
			const held = instances.get(key);
			if (held) {
				held.read.touch();
				return held.read;
			}
			const instance = new Query(async () => run(await validated(schema, args[0])));
			instances.set(key, { args, read: instance });
			return instance;
		});
	return Object.assign(read, {
		refreshIfRead: (...args: unknown[]): void => {
			void instances.get(keyOf(args))?.read.refresh();
		},
		refreshEveryRead: (which?: (...args: unknown[]) => boolean): void => {
			for (const { args, read } of instances.values())
				if (which?.(...args) ?? true) void read.refresh();
		},
	});
}

/** One live cursor: the latest value a generator yielded.
 *
 *  Not a promise, because a template `await` of it would hold the page's first render batch open until it
 *  answers. On Svelte 5.57.3 with `experimental.async`, state written in that batch reads as its previous
 *  value elsewhere, and the sidebar's groups render `hidden`. */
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

/** Declare a live cursor: a generator run once per argument set. */
query.live = function live<A extends unknown[], T>(
	open: (...args: A) => AsyncGenerator<T>,
): (...args: A) => LiveQuery<T> {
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

/** What the reader's activity log calls a write: a phrase naming the action and its object ("Drop table
 *  bronze$events"), with any principal keys it names. The function form gets the input before validation,
 *  so a write the schema refuses is named too. */
type Named = string | { text: string; principals: readonly string[] };
type Label<In> = string | ((input: In) => Named);

function thrownFailure(err: unknown): ActivityOutcome {
	if (isHttpError(err)) return { ok: false, status: err.status, detail: err.body.message };
	return { ok: false, status: null, detail: err instanceof Error ? err.message : String(err) };
}

type WriteResult = ApiResult<unknown>;

/** Declare a write. With a schema, the argument is validated before the write runs. Every call records its
 *  outcome in the activity log under `label`; a thrown error is recorded and re-thrown. */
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
