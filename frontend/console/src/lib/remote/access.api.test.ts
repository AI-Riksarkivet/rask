import { afterEach, describe, expect, it, vi } from 'vitest';

import { everyTuple } from './access.api';

/** Answers each request with the next of `pages` and returns the URLs asked. An undefined page is a 500. */
function catalogAnswering(pages: unknown[]) {
	const asked: string[] = [];
	vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
		asked.push(String(input));
		const body = pages[asked.length - 1];
		return new Response(JSON.stringify(body), { status: body === undefined ? 500 : 200 });
	});
	return asked;
}

/** The catalog stores a table's tuples under its uuid. */
const TABLE = 'table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d01';
const tuple = (user: string) => ({
	user,
	relation: 'reader',
	object: TABLE,
	condition: null,
	name: 'db$t1',
});

afterEach(() => {
	vi.unstubAllGlobals();
});

describe('everyTuple', () => {
	it('reads every page of one object, following each continuation token (LH-577 W4)', async () => {
		const asked = catalogAnswering([
			{ tuples: [tuple('user:a'), tuple('user:b')], continuation: 'c1' },
			{ tuples: [tuple('user:c')], continuation: null },
		]);

		const answer = await everyTuple({ object: TABLE });

		expect(answer).toEqual({
			ok: true,
			data: { tuples: [tuple('user:a'), tuple('user:b'), tuple('user:c')], truncated: false },
		});
		expect(asked).toEqual([
			`/api/catalog/management/v1/access/tuples?page_size=100&object=${encodeURIComponent(TABLE)}`,
			`/api/catalog/management/v1/access/tuples?page_size=100&object=${encodeURIComponent(TABLE)}&continuation=c1`,
		]);
	});
});
