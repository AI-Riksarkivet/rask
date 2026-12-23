import { expect, it, vi } from 'vitest';
import { Turns } from './turns.ts';

it('runs so many at a time in the order they came, and one that gave up its turn never runs', async () => {
	const turns = new Turns(1);
	const begun: string[] = [];
	let end = (): void => {};
	const first = turns.take(() => new Promise<void>((resolve) => (end = resolve)));
	const away = new AbortController();
	const second = turns.take(async () => void begun.push('second'), away.signal);
	void turns.take(async () => void begun.push('third'));
	void turns.take(async () => void begun.push('fourth'));
	away.abort(new Error('gone'));
	await expect(second).rejects.toThrow('gone');
	expect(begun).toEqual([]);

	end();
	await first;
	await vi.waitFor(() => expect(begun).toEqual(['third', 'fourth']));
});

it('a run that fails gives its place to the next', async () => {
	const turns = new Turns(1);
	const failed = turns.take(() => Promise.reject(new Error('no')));
	const next = vi.fn(async () => {});
	void turns.take(next);
	await expect(failed).rejects.toThrow('no');
	await vi.waitFor(() => expect(next).toHaveBeenCalled());
});
