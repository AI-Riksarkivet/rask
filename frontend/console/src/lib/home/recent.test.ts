import { expect, it } from 'vitest';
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

it('leaves out a table that its newest change dropped, deregistered or renamed away, and one made again stays', () => {
	const newestFirst = [
		commit(6, 'create_table', ['w$n$again']),
		commit(5, 'drop_table', ['w$n$again']),
		commit(4, 'rename_table', ['w$n$orders_v2'], 'w$n$orders'),
		commit(3, 'deregister_table', ['w$n$detached']),
		commit(2, 'drop_table', ['w$n$gone']),
		commit(1, 'insert', ['w$n$orders', 'w$n$detached', 'w$n$gone', 'w$n$kept']),
	];
	expect(recentTables(newestFirst).map(({ table, commit: { seq } }) => [table, seq])).toEqual([
		['w$n$again', 6],
		['w$n$orders_v2', 4],
		['w$n$kept', 1],
	]);
});
