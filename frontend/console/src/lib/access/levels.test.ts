import { describe, expect, it } from 'vitest';
import { notDone } from './levels.ts';

describe('notDone', () => {
	it.each([
		['without an answer', { status: 0, detail: 'Failed to fetch' }, 'did not answer'],
		['the server failed on', { status: 503, detail: 'Service Unavailable' }, 'failed (HTTP 503)'],
	])('does not say that a write %s was refused', (_, answer, why) => {
		expect(notDone('writer', 'taken back', answer, 'you may not')).toBe(
			`Whether writer was taken back is not confirmed, because the catalog ${why}.`,
		);
	});
});
