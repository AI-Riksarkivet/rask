import { afterEach, describe, expect, it, vi } from 'vitest';

import { setTablePolicy } from '#lib/data/remote/catalog.api.ts';
import { setNamespacePolicy } from '#lib/data/remote/namespace.api.ts';
import { setProjectPolicy } from './policies.api';

afterEach(() => {
	vi.unstubAllGlobals();
});

type Policy = Parameters<typeof setProjectPolicy>[0]['policy'];

/** The body `write` posts to `policy/set`. */
async function postedBy(write: () => Promise<unknown>): Promise<unknown> {
	const posted: unknown[] = [];
	vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
		if (String(input).endsWith('/policy/set')) posted.push(JSON.parse(String(init?.body)));
		return new Response('{}', { status: 500 });
	});
	await write();
	return posted[0];
}

describe('setting a maintenance policy', () => {
	const doors: [string, (policy: Policy) => Promise<unknown>][] = [
		['project', (policy) => setProjectPolicy({ project: 'acme', policy })],
		['namespace', (policy) => setNamespacePolicy({ namespace: 'acme-wh$gold', policy })],
		['table', (policy) => setTablePolicy({ table: 'acme-wh$gold$t', policy })],
	];

	// The catalog keeps the stored value of a field that is left out, so a field added here would switch on a step that
	// the policy has off, and one dropped here would leave a step running that the caller switched off.
	it.each(doors)('of a %s sends the fields the caller gave and no other', async (_kind, set) => {
		expect(await postedBy(() => set({ retention_days: 7 }))).toEqual({ retention_days: 7 });
		const off = {
			compact_enabled: false,
			cleanup_enabled: false,
			optimize_indices_enabled: false,
		};
		expect(await postedBy(() => set(off))).toEqual(off);
	});
});
