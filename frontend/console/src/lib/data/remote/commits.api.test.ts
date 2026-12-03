/**
 * The console's one read of the commit feed's newest page, as Home and the workbench's Events panel read
 * it: a page the catalog refuses because its feed seats are taken (429) is asked again after the wait
 * its `Retry-After` names, and a page refused every time is answered as the failure it is.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

import { readRecentCommits, SEATED_ATTEMPTS } from './commits.api';

const THROTTLED = {
	status: 429,
	code: 21,
	detail: 'the catalog is serving as many pages of the commit feed as it allows at once',
};

/** A catalog answering each read with the next of `answers`, and the waits the read slept. */
function catalogAnswering(answers: ('throttled' | 'page')[]) {
	let asked = 0;
	vi.stubGlobal('fetch', async () => {
		const answer = answers[asked];
		asked += 1;
		return answer === 'page'
			? new Response(JSON.stringify({ events: [], cursor: 7, reset: false }), { status: 200 })
			: new Response(JSON.stringify(THROTTLED), {
					status: 429,
					headers: { 'content-type': 'application/problem+json', 'retry-after': '2' },
				});
	});
	const slept: number[] = [];
	return { asked: () => asked, slept, sleep: async (ms: number) => void slept.push(ms) };
}

afterEach(() => {
	vi.unstubAllGlobals();
});

describe('readRecentCommits', () => {
	it('asks a throttled page again after the wait the catalog named', async () => {
		const catalog = catalogAnswering(['throttled', 'page']);

		const read = await readRecentCommits(500, catalog.sleep);

		expect([read, catalog.asked(), catalog.slept]).toEqual([{ ok: true, data: [] }, 2, [2000]]);
	});

	it('answers a page throttled every time as the failure it is', async () => {
		const catalog = catalogAnswering(Array(SEATED_ATTEMPTS + 1).fill('throttled'));

		const read = await readRecentCommits(500, catalog.sleep);

		expect([read.ok, !read.ok && read.status, catalog.asked(), catalog.slept]).toEqual([
			false,
			429,
			SEATED_ATTEMPTS,
			Array(SEATED_ATTEMPTS - 1).fill(2000),
		]);
	});
});
