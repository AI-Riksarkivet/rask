import * as v from 'valibot';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { writeFailed } from '#lib/write-failed.ts';

/** What stops a table, a namespace or a warehouse from being taken away. */
export const ProtectionSchema = mirrors<components['schemas']['ProtectionResponse']>()(
	v.object({
		id: v.string(),
		protected: v.boolean(),
		set_by: v.optional(v.nullable(v.string())),
	}),
);
export type Protection = v.InferOutput<typeof ProtectionSchema>;

type ProtectionRead = {
	readonly current: ApiResult<Protection> | undefined;
	refresh(): Promise<void>;
};

/** One object's protection as its settings show it and change it. Make a new one for another object. */
export class ProtectionOf {
	readonly #read: () => ProtectionRead | null;
	readonly #write: (protect: boolean) => Promise<ApiResult<Protection>>;
	readonly #words: { kind: string; rule: string };
	/** What the last write answered; it wins over the older read. */
	#answered = $state.raw<Protection | null>(null);
	busy = $state(false);
	problem = $state<string | null>(null);
	/** Whether the question about clearing it is open. */
	clearing = $state(false);

	constructor(
		read: () => ProtectionRead | null,
		write: (protect: boolean) => Promise<ApiResult<Protection>>,
		words: {
			/** `table`. */
			kind: string;
			/** Who may change it, as `writeFailed` takes it. */
			rule: string;
		},
	) {
		this.#read = read;
		this.#write = write;
		this.#words = words;
	}

	get read(): ApiResult<Protection> | undefined {
		return this.#read()?.current;
	}

	get #known(): Protection | null {
		return this.#answered ?? (this.read?.ok ? this.read.data : null);
	}

	get on(): boolean {
		return this.#known?.protected === true;
	}

	/** Who protected it, where the catalog tells. */
	get by(): string | null {
		return this.#known?.set_by ?? null;
	}

	async set(protect: boolean): Promise<void> {
		if (this.busy) return;
		this.busy = true;
		this.problem = null;
		try {
			const res = await this.#write(protect);
			if (res.ok) {
				this.#answered = res.data;
				this.clearing = false;
			} else {
				this.problem = this.#failed(res);
				this.readAgain();
			}
		} finally {
			this.busy = false;
		}
	}

	#failed(failure: ApiFailure): string {
		return writeFailed(failure, {
			act: `change this ${this.#words.kind}’s protection`,
			maybe: 'the protection may have changed',
			rule: this.#words.rule,
		});
	}

	/** After an answer that shows that somebody else changed it. */
	readAgain(): void {
		this.#answered = null;
		void this.#read()?.refresh();
	}

	/** Asks for the change; the switch moves once the catalog has answered. */
	press(protect: boolean): void {
		if (protect) void this.set(true);
		else {
			this.problem = null;
			this.clearing = true;
		}
	}
}
