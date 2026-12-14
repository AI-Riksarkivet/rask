import { describe, expect, it } from 'vitest';
import type { Commit } from '#lib/api/commit-feed.ts';
import { recentTables } from './recent';

const commit = (
	seq: number,
	operation: string,
	tables: string[],
	renamedFrom: string | null = null,
): Commit => ({
	seq,
	id: `e${seq}`,
	at: null,
	state: null,
	job: null,
	operation,
	tables,
	author: null,
	renamedFrom,
});

describe('the recent tables', () => {
	it('mark a table its newest change dropped, deregistered or renamed away as ended, and no other', () => {
		const newestFirst = [
			commit(4, 'rename_table', ['w$n$orders_v2'], 'w$n$orders'),
			commit(3, 'deregister_table', ['w$n$detached']),
			commit(2, 'drop_table', ['w$n$gone']),
			commit(1, 'insert', ['w$n$orders', 'w$n$gone', 'w$n$kept']),
		];
		expect(recentTables(newestFirst).map(({ table, ended }) => [table, ended])).toEqual([
			['w$n$orders_v2', false],
			['w$n$orders', true],
			['w$n$detached', true],
			['w$n$gone', true],
			['w$n$kept', false],
		]);
	});
});
