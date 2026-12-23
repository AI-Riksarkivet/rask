import { describe, expect, it } from 'vitest';
import { daysInWords, timeLeft } from './trash.ts';

describe('how long what is dropped can be restored', () => {
	it.each([
		[1, '1 day'],
		[1.5, '36 hours'],
		[0.04, '58 minutes'],
	])('says a grace period of %d days as %s', (days, words) => {
		expect(daysInWords(days)).toBe(words);
	});

	it.each([
		['2023-12-25T12:00:00Z', 'in 2 days'],
		['2023-12-25T11:00:00Z', 'in 47 hours'],
		['2023-12-23T13:59:00Z', 'in 119 minutes'],
		['2023-12-23T12:00:20Z', 'in less than a minute'],
	])('says how long it is until %s', (at, words) => {
		expect(timeLeft(at, Date.parse('2023-12-23T12:00:00Z'))).toBe(words);
	});
});
