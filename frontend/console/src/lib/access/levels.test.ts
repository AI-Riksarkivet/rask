import { describe, expect, it } from 'vitest';
import { notDone } from './levels.ts';

describe('notDone', () => {
	it('does not say that a write without an answer was refused', () => {
		const answer = { status: 0, detail: 'Failed to fetch' };
		expect(notDone('writer', 'taken back', answer, 'you may not')).toBe(
			'Whether writer was taken back is not confirmed, because the catalog did not answer.',
		);
	});
});
