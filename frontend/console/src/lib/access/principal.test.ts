import { describe, expect, it } from 'vitest';
import { principalKey } from './principal.ts';

describe('principalKey', () => {
	it.each([
		['a stored plain key loses its prefix', 'user:dex~alice', 'dex~alice'],
		[
			'a stored encoded key is decoded',
			'user:kubernetes~system%3Aserviceaccount%3Adefault%3Arask-sa-maintenance',
			'kubernetes~system:serviceaccount:default:rask-sa-maintenance',
		],
		[
			'a userset is left as written',
			'role:6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f#assignee',
			'role:6f1c2b8e-1d2a-4c3b-9e8f-0a1b2c3d4e5f#assignee',
		],
		['a malformed escape is shown undecoded', 'user:dex~100%', 'dex~100%'],
		['a key already bare is left as written', 'dex~alice', 'dex~alice'],
	])('%s', (_, subject, key) => {
		expect(principalKey(subject)).toBe(key);
	});
});
