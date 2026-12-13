import { describe, expect, it } from 'vitest';

import type { ApiResult } from '#lib/api/client.ts';
import {
	createNameBatcher,
	machineName,
	machineOf,
	NAMES_PER_CALL,
	type PrincipalName,
} from './principal-names';

/** A names door that knows `known`, recording the keys of each call it answered. */
function doorKnowing(known: Record<string, string>, fail = false) {
	const calls: string[][] = [];
	const door = async (keys: readonly string[]): Promise<ApiResult<PrincipalName[]>> => {
		calls.push([...keys]);
		if (fail) return { ok: false, status: 503, detail: 'catalog unavailable' };
		return {
			ok: true,
			data: keys.map((key) => ({ key, display_name: known[key] ?? null, email: null })),
		};
	};
	return { calls, door };
}

describe('createNameBatcher', () => {
	it('sends every key asked in one turn once, at most 100 a call, and answers each from its call', async () => {
		const { calls, door } = doorKnowing({ 'dex~k0': 'Kim Noll' });
		const batcher = createNameBatcher(door);
		const keys = Array.from({ length: 2 * NAMES_PER_CALL + 50 }, (_, i) => `dex~k${i}`);

		const answers = await Promise.all([...keys, 'dex~k0', 'dex~k1'].map(batcher.request));

		expect(calls.map((c) => c.length)).toEqual([100, 100, 50]);
		expect(new Set(calls.flat()).size).toBe(keys.length);
		expect(answers[0]).toEqual({ key: 'dex~k0', display_name: 'Kim Noll', email: null });
		expect(answers[1]).toEqual({ key: 'dex~k1', display_name: null, email: null });
		// A key asked again later is answered from the first call.
		expect(await batcher.request('dex~k0')).toEqual(answers[0]);
		expect(calls).toHaveLength(3);
	});

	it('answers null for every key of a call the door refuses', async () => {
		const { calls, door } = doorKnowing({ 'dex~a': 'Ann' }, true);
		const batcher = createNameBatcher(door);

		expect(await Promise.all(['dex~a', 'dex~b'].map(batcher.request))).toEqual([null, null]);
		expect(calls).toEqual([['dex~a', 'dex~b']]);
	});
});

describe('machineOf', () => {
	it.each([
		['kubernetes~system:serviceaccount:default:rask-sa-maintenance', 'rask-sa-maintenance'],
		['corp-client~etl', 'etl'],
		['dex~08a8684b', null],
		['kubernetes~system:node:n1', null],
		['role:6f1c#assignee', null],
	])('%s names %s', (key, name) => {
		const machine = machineOf(key);
		expect(machine === null ? null : machineName(machine)).toBe(name);
	});
});
