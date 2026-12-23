import { describe, expect, it } from 'vitest';

import { keptInWords, policyRequestFrom, type PolicyDraft } from '#lib/policies.ts';

const draft = (extra: Partial<PolicyDraft> = {}): PolicyDraft => ({
	retention_days: null,
	retain_versions: null,
	interval: null,
	target: null,
	enabled: true,
	...extra,
});

describe('keptInWords', () => {
	it.each([
		[true, null, 1, 'Only the newest version is kept.'],
		[true, null, 5, 'Only the newest 5 versions are kept.'],
		[true, 1, null, 'A version is kept for 1 day.'],
		// The bounds are stored, and nothing is removed while the clean-up is off.
		[false, 7, 5, 'Every version is kept.'],
	])('with the clean-up %s, %s days and the newest %s', (cleanup, days, newest, words) => {
		const policy = { cleanup_enabled: cleanup, retention_days: days, retain_versions: newest };

		expect(keptInWords(policy)).toBe(words);
	});
});

describe('policyRequestFrom', () => {
	it('switches every step on when the form is switched on', () => {
		const body = policyRequestFrom(draft(), draft());

		expect(body.compact_enabled).toBe(true);
		expect(body.cleanup_enabled).toBe(true);
		expect(body.optimize_indices_enabled).toBe(true);
	});

	it('switches every step off when the form is switched off', () => {
		// Cleanup deletes old versions, so it must not run where the owner switched maintenance off.
		const body = policyRequestFrom(draft({ enabled: false }), draft());

		expect(body.compact_enabled).toBe(false);
		expect(body.cleanup_enabled).toBe(false);
		expect(body.optimize_indices_enabled).toBe(false);
	});

	it('erases a field the person emptied, and leaves out one that was empty all along', () => {
		// The catalog keeps the stored value of a field that is left out, and erases one sent as null.
		const body = policyRequestFrom(
			draft({ retention_days: 30 }),
			draft({ retention_days: 30, retain_versions: 5 }),
		);

		expect(body).toEqual({
			compact_enabled: true,
			cleanup_enabled: true,
			optimize_indices_enabled: true,
			retention_days: 30,
			retain_versions: null,
		});
	});

	it('sends each filled field under the catalog’s name for it', () => {
		const body = policyRequestFrom(
			draft({ retention_days: 30, retain_versions: 5, interval: 6, target: 1_000_000 }),
			draft(),
		);

		expect(body.retention_days).toBe(30);
		expect(body.retain_versions).toBe(5);
		expect(body.compact_interval_hours).toBe(6);
		expect(body.target_rows_per_fragment).toBe(1_000_000);
	});

	it('keeps a zero, which is a value and not an absence', () => {
		const body = policyRequestFrom(draft({ retention_days: 0 }), draft());

		expect(body.retention_days).toBe(0);
	});
});
