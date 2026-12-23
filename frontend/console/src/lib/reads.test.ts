import { afterEach, describe, expect, it, vi } from 'vitest';

import { query, unanswered } from './reads.svelte';

/** A read that waits for the test to answer each of its starts, in any order. */
function heldRead<T = string>() {
	const answer: ((value: T) => void)[] = [];
	const read = query(() => new Promise<T>((resolve) => answer.push(resolve)));
	return { read, answer };
}

/** A read whose starts come back one after another with what `ends` says; an `Error` is thrown. */
function scriptedRead(...ends: unknown[]) {
	return query(async () => {
		const end = ends.shift();
		if (end instanceof Error) throw end;
		return end;
	});
}

/** Lets pending promises finish. A read starts only after its input has been validated. */
const settle = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));

afterEach(() => {
	vi.useRealTimers();
});

describe('query', () => {
	it('keeps the newest read when an older one lands after it', async () => {
		const { read, answer } = heldRead();
		const held = read();
		void held.refresh();
		await settle();

		answer[1]!('newer');
		await settle();
		answer[0]!('older');
		await settle();

		expect(held.current).toBe('newer');
		expect(held.loading).toBe(false);
	});

	it('stays loading while the newest read is out, though an older one landed', async () => {
		const { read, answer } = heldRead();
		const held = read();
		void held.refresh();
		await settle();

		answer[0]!('older');
		await settle();

		expect(held.loading).toBe(true);
		expect(held.current).toBeUndefined();
	});
});

describe('a read that was answered before', () => {
	it.each([
		['a 401', { ok: false, status: 401 }],
		['a 429', { ok: false, status: 429 }],
		['a throw', new Error('down')],
	])(
		'keeps that answer over %s, and stands as unanswered until it is answered again',
		async (_, failure) => {
			const refused = { ok: false, status: 404 };
			const held = scriptedRead({ ok: true }, failure, refused)();
			await settle();

			void held.refresh();
			await settle();
			expect(held.current).toEqual({ ok: true });
			expect(held.error).toBeUndefined();
			expect(unanswered.has(held)).toBe(true);

			void held.refresh();
			await settle();
			expect(held.current).toEqual(refused);
			expect(unanswered.has(held)).toBe(false);
		},
	);
});

describe('visit', () => {
	it('shows no answer kept from before it, and the one read during it', async () => {
		const { read, answer } = heldRead();
		const held = read();
		await settle();
		answer[0]!('kept');
		await settle();
		void held.refresh();
		const visit = held.visit();
		await settle();

		expect(held.current).toBe('kept');
		expect(visit.settled).toBe(false);
		expect(visit.current).toBeUndefined();

		answer[1]!('read now');
		await settle();
		expect(visit.settled).toBe(true);
		expect(visit.current).toBe('read now');
	});

	it('keeps the answer it saw over a later read without one, which a visit that saw none shows', async () => {
		const down = { ok: false, status: 503 };
		const held = scriptedRead({ ok: true }, down)();
		const sawTheAnswer = held.visit();
		await settle();
		void held.refresh();
		const fromTheSecond = held.visit();
		await settle();
		const justAfter = held.visit();

		expect(sawTheAnswer.current).toEqual({ ok: true });
		for (const visit of [fromTheSecond, justAfter]) {
			expect(visit.settled).toBe(true);
			expect(visit.current).toEqual(down);
		}
	});

	it("counts an answer that settled within the reuse window as this visit's", async () => {
		const { read, answer } = heldRead();
		read();
		await settle();
		answer[0]!('just read');
		await settle();
		const visit = read().visit();

		expect(visit.settled).toBe(true);
		expect(visit.current).toBe('just read');
	});
});

describe('a refresh nobody waits for', () => {
	it('that fails is kept as the read’s error and is no unhandled rejection', async () => {
		const unhandled: unknown[] = [];
		const note = (reason: unknown): void => void unhandled.push(reason);
		process.on('unhandledRejection', note);
		try {
			const read = query(async (): Promise<string> => {
				throw new Error('refused');
			});
			void read().refresh();
			read.refreshIfRead();
			read.refreshEveryRead();
			await settle();
			await settle();

			expect(unhandled).toEqual([]);
			expect(read().error).toEqual(new Error('refused'));
		} finally {
			process.off('unhandledRejection', note);
		}
	});
});
