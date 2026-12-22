import { describe, expect, it } from 'vitest';

import { cursorMoved, shouldRead } from './live.svelte';

describe('the first read is unconditional', () => {
	it('reads before any cursor has connected', () => {
		expect(shouldRead({ started: false, keyChanged: false, cursorMoved: false })).toBe(true);
	});

	it('does not read again once started and nothing has changed', () => {
		expect(shouldRead({ started: true, keyChanged: false, cursorMoved: false })).toBe(false);
	});
});

describe('a navigation re-reads at once', () => {
	it('reads when the key changed, without waiting for the estate to move', () => {
		expect(shouldRead({ started: true, keyChanged: true, cursorMoved: false })).toBe(true);
	});
});

describe('a cursor advance re-reads', () => {
	it('reads when the cursor moved', () => {
		expect(shouldRead({ started: true, keyChanged: false, cursorMoved: true })).toBe(true);
	});
});

describe('the first cursor to arrive is not a change', () => {
	it('treats undefined → first value as NOT a move', () => {
		expect(cursorMoved(undefined, 137)).toBe(false);
	});

	it('treats a later advance as a move', () => {
		expect(cursorMoved(137, 138)).toBe(true);
	});

	it('treats the SAME value arriving again as no move', () => {
		expect(cursorMoved(137, 137)).toBe(false);
	});

	it('treats a cursor going BACKWARDS as a move', () => {
		// A lower cursor is a stream that started over.
		expect(cursorMoved(138, 137)).toBe(true);
	});

	it('treats a cursor DISAPPEARING as a move', () => {
		expect(cursorMoved(137, undefined)).toBe(true);
	});

	it('is not fooled by zero', () => {
		expect(cursorMoved(undefined, 0)).toBe(false);
		expect(cursorMoved(0, 1)).toBe(true);
	});
});
